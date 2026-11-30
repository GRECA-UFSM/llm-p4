#!/usr/bin/env python3
"""Measure how stable this machine's inference throughput actually is.

Observed so far: two identical runs of gemma3:4b (same model, same prompt of
305 tokens, same ~67 output tokens, model already warm) produced 34.7 and
11.7 tok/s — a 3x difference with no change in configuration. Prompt
evaluation and generation both scaled by the same factor, so it is the GPU's
effective throughput that varies, not anything in the experiment.

That matters because Figure 5 of the paper reports mean cycle latency. If the
machine itself varies 3x between runs, the figure measures the machine's mood
rather than the strategies, and 342 sequential runs would bake that in.

This script repeats ONE identical request N times, straight at Ollama, with
no Mininet and no controller, and reports the dispersion.

    python3 controller/throughput_check.py --model gemma3:4b --runs 12
"""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

from noms.registry import think_setting


def _ensure_parent(path):
    """Create the parent directory of an output path.

    Writing only at the end of a long job and failing because the directory
    does not exist throws away the work.
    """
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)


PROMPT = (
    "Apply the operator policy to each flow. The decision applies to the LAST "
    "observation in that flow's observations list. Any earlier observations "
    "are temporal context. avg_mbps>8.0 AND dur_s>15.0 -> mark. Otherwise -> "
    "allow.\nTelemetry:\n"
    '[{"flow_id":20870,"observations":[{"mbps":15.45,"avg_mbps":9.13,'
    '"dur_s":70.0,"obs":7,"flow_id":20870}]}]\n'
    'Reply JSON: {"decisions":[{"flow_id":<int>,"action":"allow|mark",'
    '"confidence":<0-1>,"justification":"<reason>"}],"summary":"<status>"}'
)
SYSTEM = ("You enforce operator policy on flow telemetry. Only actions: "
          "allow or mark. Reply JSON only.")


def one(url, model, num_ctx, num_predict, seed, timeout):
    body = {"model": model, "stream": False, "format": "json",
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": PROMPT}],
            "options": {"temperature": 0.0, "num_ctx": num_ctx,
                        "num_predict": num_predict, "seed": seed},
            "keep_alive": "10m"}
    if think_setting(model) is not None:
        body["think"] = think_setting(model)
    blob = json.dumps(body).encode()
    req = urllib.request.Request(f"{url.rstrip('/')}/api/chat", data=blob,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    t0 = time.perf_counter_ns()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode())
    except Exception as e:                                   # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    wall = (time.perf_counter_ns() - t0) / 1e6
    ev, evd = j.get("eval_count"), j.get("eval_duration")
    pe, ped = j.get("prompt_eval_count"), j.get("prompt_eval_duration")
    return {
        "wall_ms": wall,
        "load_ms": (j.get("load_duration") or 0) / 1e6,
        "prompt_tokens": pe,
        "prompt_eval_ms": (ped or 0) / 1e6,
        "output_tokens": ev,
        "gen_ms": (evd or 0) / 1e6,
        "tok_s": (ev / (evd / 1e9)) if ev and evd else None,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ollama-url", default="http://10.0.2.2:11434")
    p.add_argument("--model", default="gemma3:4b")
    p.add_argument("--runs", type=int, default=12)
    p.add_argument("--num-ctx", type=int, default=4096)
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
    p.add_argument("--timeout", type=float, default=180.0)
    p.add_argument("--out", default="throughput_check.csv")
    a = p.parse_args()

    print(f"{a.model} at {a.ollama_url}, {a.runs} identical requests, "
          f"num_ctx={a.num_ctx}\n")
    print(f"{'#':>3}{'wall':>10}{'load':>8}{'prompt':>10}{'gen':>10}"
          f"{'out tok':>9}{'tok/s':>9}")
    rows = []
    for i in range(1, a.runs + 1):
        r = one(a.ollama_url, a.model, a.num_ctx, a.num_predict,
                a.seed, a.timeout)
        if "error" in r:
            print(f"{i:>3}  {r['error']}")
            continue
        rows.append(r)
        ts = f"{r['tok_s']:.1f}" if r["tok_s"] else "-"
        print(f"{i:>3}{r['wall_ms']:>9.0f}ms{r['load_ms']:>7.0f}ms"
              f"{r['prompt_eval_ms']:>9.0f}ms{r['gen_ms']:>9.0f}ms"
              f"{str(r['output_tokens']):>9}{ts:>9}")

    if len(rows) < 2:
        print("\nnot enough successful requests to judge stability")
        return 1

    tps = [r["tok_s"] for r in rows if r["tok_s"]]
    walls = [r["wall_ms"] for r in rows]
    # The first request can still pay warm-up costs; report both.
    def stats(v, unit):
        m = statistics.mean(v)
        sd = statistics.pstdev(v)
        return (f"mean={m:.1f}{unit} sd={sd:.1f} cv={100*sd/m:.1f}% "
                f"min={min(v):.1f} max={max(v):.1f} "
                f"spread={max(v)/min(v):.2f}x")
    print(f"\nwall      {stats(walls, 'ms')}")
    if tps:
        print(f"tok/s     {stats(tps, '')}")
        if len(tps) > 2:
            print(f"excl.1st  {stats(tps[1:], '')}")

    _ensure_parent(a.out)
    with open(a.out, "w") as f:
        f.write("run,wall_ms,load_ms,prompt_tokens,prompt_eval_ms,"
                "output_tokens,gen_ms,tok_s\n")
        for i, r in enumerate(rows, 1):
            f.write(f"{i},{r['wall_ms']:.1f},{r['load_ms']:.1f},"
                    f"{r['prompt_tokens']},{r['prompt_eval_ms']:.1f},"
                    f"{r['output_tokens']},{r['gen_ms']:.1f},"
                    f"{r['tok_s'] or ''}\n")
    print(f"\nwritten: {a.out}")
    print("A spread near 1.0x means the machine is stable and Figure 5 is "
          "measuring the models. A spread of 2x or more means it is not, and "
          "the campaign needs repetitions interleaved across configurations "
          "rather than grouped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
