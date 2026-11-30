#!/usr/bin/env python3
"""Probe /v1/systemone in isolation, without Mininet, BMv2 or the controller.

Use this to find out WHY a request is rejected. It sends, in order:

  1. the documented minimal example (string state, one question)
  2. the same, with the campaign's model tag
  3. object state, as the experiment uses
  4. the experiment's exact payload for SO, SW_N3 and SW_N5

and prints the HTTP status plus the server's {"error": ...} message for each.
The first variant that fails localises the problem.

    python3 controller/systemone_probe.py --model nimble:9b
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from noms import context as noms_context                   # noqa: E402
from noms.systemone import build_request                   # noqa: E402


class _Obs:
    def __init__(self, mbps, dur):
        self.throughput_bps = mbps * 1e6
        self.flow_duration_s = dur
        self.wall_time = 0.0


class _Flow:
    def __init__(self, obs):
        self.observations = obs


def post(url, body, timeout=120.0):
    blob = json.dumps(body, separators=(",", ":")).encode()
    req = urllib.request.Request(url, data=blob,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode(), len(blob)
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            raw = json.loads(raw).get("error", raw)
        except Exception:
            pass
        return e.code, raw, len(blob)
    except Exception as e:                                   # noqa: BLE001
        return None, f"{type(e).__name__}: {e}", len(blob)


CONTEXT_LIMITS = {"tev1:4b": 2050, "tev1:0.8b": 2050, "nimble:9b": 8192}


def show(label, status, body, nbytes, model=None):
    ok = status == 200
    print(f"\n[{'OK ' if ok else 'ERR'}] {label}")
    print(f"      status={status}  request={nbytes} B")
    if ok:
        try:
            j = json.loads(body)
            ans = j.get("answers", {})
            k = next(iter(ans)) if ans else None
            print(f"      model={j.get('model')}  usage={j.get('usage')}")
            if k:
                print(f"      answer[{k}]={json.dumps(ans[k])[:220]}")
            # Headroom against the model's loaded context. The docs note that
            # shared state is counted again for every question scored
            # separately, so token count grows faster than request bytes.
            ti = (j.get("usage") or {}).get("input_tokens")
            lim = CONTEXT_LIMITS.get(model or j.get("model"))
            if ti and lim:
                pct = 100.0 * ti / lim
                flag = "  <-- TIGHT" if pct > 80 else ""
                print(f"      context: {ti}/{lim} tokens "
                      f"({pct:.1f}%), headroom {lim - ti}{flag}")
        except Exception:
            print(f"      {body[:220]}")
    else:
        print(f"      error: {str(body)[:400]}")
    return ok


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", default="http://10.0.2.2:11434")
    p.add_argument("--model", default="nimble:9b")
    p.add_argument("--keep-alive", default="10m")
    a = p.parse_args()
    url = f"{a.base_url.rstrip('/')}/v1/systemone"
    print(f"POST {url}\nmodel: {a.model}")

    # 1. the documented minimal example, verbatim
    doc = {"model": "nimble",
           "state": "Our checkout has returned 500 errors since 9am.",
           "questions": {"label": {
               "type": "choice",
               "instructions": "Which label fits this ticket?",
               "criteria": {"billing": "Payments and refunds",
                            "bug": "Software errors",
                            "account": "Login and account access"}}}}
    show("1. documented example, model 'nimble'", *post(url, doc), model="nimble")

    # 2. same shape, this campaign's tag
    d2 = dict(doc, model=a.model)
    show(f"2. documented example, model '{a.model}'", *post(url, d2), model=a.model)

    # 3. object state instead of string
    d3 = dict(d2, state={"flows": [{"flow_id": "1", "observations": [
        {"flow_id": "1", "mbps": 15.0, "avg_mbps": 15.0,
         "dur_s": 30.0, "obs": 3}]}]})
    show("3. object state", *post(url, d3), model=a.model)

    # 4. with keep_alive
    d4 = dict(d3, keep_alive=a.keep_alive)
    show(f"4. object state + keep_alive={a.keep_alive!r}", *post(url, d4), model=a.model)

    # 5. the experiment's own payloads
    flows = {1: _Flow([_Obs(0.5, 10), _Obs(0.5, 20), _Obs(50.0, 30),
                       _Obs(50.0, 40), _Obs(50.0, 50)]),
             2: _Flow([_Obs(0.7, 10), _Obs(0.7, 20), _Obs(0.7, 30),
                       _Obs(0.7, 40), _Obs(0.7, 50)])}
    for label in ("SO", "SW_N3", "SW_N5"):
        ctx = noms_context.build_context(flows, label)
        body, qmap = build_request(a.model, ctx, keep_alive=a.keep_alive)
        ok = show(f"5. experiment payload {label} "
                  f"({len(qmap)} question(s), {len(ctx)} flow(s))",
                  *post(url, body), model=a.model)
        if not ok:
            print("      --- payload sent ---")
            print(json.dumps(body, indent=2)[:1500])

    print("\nRead the first ERR above: that is where the shape diverges from "
          "what the server accepts.")
    lim = CONTEXT_LIMITS.get(a.model)
    if lim:
        print(f"Context for {a.model} is {lim} tokens. Because the shared "
              f"state is re-counted per question, input_tokens grows with the "
              f"number of flows: check the SW_N5 line above, which is the "
              f"worst case of the campaign.")


if __name__ == "__main__":
    sys.exit(main() or 0)
