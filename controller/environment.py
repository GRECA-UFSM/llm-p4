#!/usr/bin/env python3
"""Capture environment and provenance for a campaign (paper Section IV-A).

Writes environment.json with everything needed to say where a number came
from, and an environment_fingerprint that the aggregate uses to refuse to mix
runs from different machines or runtimes.

Records model digests as actually served. This matters here: the decision
models had to be re-pulled because the earlier download was "in a format that
is no longer supported", so the old digests are meaningless.

    python3 controller/environment.py --ollama-url http://10.0.2.2:11434 \
        --out results/<campaign>/environment.json
"""
import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# Written on the inference host by controller/capture_host_env.ps1.
HOST_ENV_PATH = os.path.join(ROOT, "host_env.json")


def sh(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True,
                           text=True, timeout=timeout)
        return r.stdout.strip() or None
    except Exception:                                        # noqa: BLE001
        return None


def get_json(url, timeout=15):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:                                   # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def post_json(url, body, timeout=20):
    blob = json.dumps(body).encode()
    req = urllib.request.Request(url, data=blob, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:                                   # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def sha256_file(path):
    if not os.path.exists(path):
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_host_env(path=HOST_ENV_PATH):
    """Inference host record, for when Ollama runs outside this machine."""
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"WARNING: ignoring unreadable {path}: {e}", file=sys.stderr)
        return None
    return data if isinstance(data, dict) else None


def collect_gpu(host_env):
    """GPU of the machine doing inference: the host record wins over local."""
    recorded = (host_env or {}).get("gpu") or {}
    if recorded.get("nvidia_smi"):
        return {"nvidia_smi": recorded["nvidia_smi"],
                "cuda_from_driver": recorded.get("cuda_from_driver"),
                "source": "host_env.json"}
    local = sh("nvidia-smi --query-gpu=name,uuid,memory.total,"
               "driver_version --format=csv,noheader")
    return {"nvidia_smi": local,
            # Newer drivers print "CUDA UMD Version: x.y".
            "cuda_from_driver": sh("nvidia-smi | grep -oE "
                                   "'CUDA( UMD)? Version: *[0-9.]+'"),
            "source": "local" if local else None}


CODE_FILES = [
    "controller/llm_controller.py", "controller/noms/policy.py",
    "controller/noms/context.py", "controller/noms/backends.py",
    "controller/noms/systemone.py", "controller/noms/registry.py",
    "controller/noms/parsing.py", "controller/run_experiment.py",
    "controller/campaign_runner.py", "controller/analysis.py",
    "controller/scenarios.json", "controller/operator_policy.json",
    "src/main_static_llm.p4",
]


def code_config_hash(params):
    """Deterministic hash of the code and configuration that produce results.

    Sec. 11: the project may not be a git repository, so git_commit can be
    None. A fingerprint that leans on it would be weak exactly when it
    matters. This hashes the files that decide behaviour plus the numeric
    parameters, so any change invalidates the preflight.
    """
    h = hashlib.sha256()
    for rel in CODE_FILES:
        path = os.path.join(ROOT, rel)
        h.update(rel.encode())
        h.update((sha256_file(path) or "missing").encode())
    for k in sorted(params):
        h.update(f"{k}={params[k]}".encode())
    return h.hexdigest()


def collect(ollama_url, models, params=None):
    base = ollama_url.rstrip("/")
    host_env = load_host_env()
    env = {
        "collected_at_utc": datetime.now(timezone.utc).isoformat(),
        "host": {
            "hostname": platform.node(),
            "os": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "cpu_model": (sh("lscpu | grep 'Model name' | cut -d: -f2")
                          or sh("sysctl -n machdep.cpu.brand_string")),
            "cpu_count": os.cpu_count(),
            "ram_total": sh("free -h | awk '/^Mem:/{print $2}'")
                         or sh("sysctl -n hw.memsize"),
        },
        "inference_host": ({k: v for k, v in host_env.items() if k != "gpu"}
                           if host_env else None),
        "gpu": collect_gpu(host_env),
        "ollama": {},
        "models": {},
        "code": {
            "git_commit": sh(f"git -C {ROOT} rev-parse HEAD"),
            "git_dirty": bool(sh(f"git -C {ROOT} status --porcelain")),
            "git_branch": sh(f"git -C {ROOT} rev-parse --abbrev-ref HEAD"),
        },
        "config": {
            "scenarios_sha256": sha256_file(
                os.path.join(HERE, "scenarios.json")),
            "operator_policy_sha256": sha256_file(
                os.path.join(HERE, "operator_policy.json")),
            "p4_sha256": sha256_file(
                os.path.join(ROOT, "src", "main_static_llm.p4")),
        },
    }

    ver = get_json(f"{base}/api/version")
    env["ollama"]["version"] = ver.get("version") or ver.get("error")
    env["ollama"]["url"] = base
    env["ollama"]["running"] = get_json(f"{base}/api/ps")

    tags = get_json(f"{base}/api/tags")
    served = {m.get("name"): m for m in (tags.get("models") or [])}
    for m in models:
        entry = served.get(m) or served.get(f"{m}:latest")
        info = post_json(f"{base}/api/show", {"model": m})
        det = (entry or {}).get("details") or {}
        env["models"][m] = {
            "present": entry is not None,
            # The digest ACTUALLY served. Never hardcode these: tags are
            # re-published, and a stale local copy can be unusable.
            "digest": (entry or {}).get("digest"),
            "size": (entry or {}).get("size"),
            "modified_at": (entry or {}).get("modified_at"),
            "parameter_size": det.get("parameter_size"),
            "quantization_level": det.get("quantization_level"),
            "family": det.get("family"),
            "context_length": ((info.get("model_info") or {}) if isinstance(info, dict) else {}),
        }
        ctx = env["models"][m]["context_length"]
        if isinstance(ctx, dict):
            env["models"][m]["context_length"] = next(
                (v for k, v in ctx.items() if k.endswith("context_length")), None)

    # Fingerprint: GPU + runtime + model digests + code + config. The
    # aggregate refuses to mix runs whose fingerprints differ.
    env["code"]["code_config_hash"] = code_config_hash(params or {
        "num_ctx": 4096, "num_predict": 2048, "tel_window_s": 10.0,
        "aggr_window_s": 0.5, "thr_mbps": 8.0, "thr_dur_s": 15.0,
    })
    env["config"]["code_config_hash"] = env["code"]["code_config_hash"]

    parts = [
        str(env["gpu"]["nvidia_smi"]),
        str((env["inference_host"] or {}).get("cpu_model")
            or env["host"]["cpu_model"]),
        str(env["ollama"]["version"]),
        # Sec. 11: the code/config hash carries the weight, not git.
        str(env["code"]["code_config_hash"]),
        str(env["code"]["git_commit"]),
        str(env["config"]["scenarios_sha256"]),
        str(env["config"]["operator_policy_sha256"]),
    ] + [str(env["models"][m].get("digest")) for m in sorted(models)]
    env["environment_fingerprint"] = hashlib.sha256(
        "|".join(parts).encode()).hexdigest()[:16]
    return env


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ollama-url", default="http://10.0.2.2:11434")
    p.add_argument("--models", nargs="*", default=None)
    p.add_argument("--out", default="environment.json")
    a = p.parse_args()

    if a.models is None:
        sys.path.insert(0, HERE)
        from noms.registry import PAPER_MODELS, DECISION_MODELS
        a.models = list(PAPER_MODELS) + list(DECISION_MODELS)

    env = collect(a.ollama_url, a.models)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    json.dump(env, open(a.out, "w"), indent=2)

    print(f"fingerprint: {env['environment_fingerprint']}")
    print(f"ollama     : {env['ollama']['version']}")
    print(f"gpu        : {env['gpu']['nvidia_smi'] or '(no nvidia-smi)'}")
    print(f"cuda       : {env['gpu']['cuda_from_driver']}")
    print(f"gpu source : {env['gpu']['source']}")
    print(f"cpu        : {env['host']['cpu_model']}")
    if env["inference_host"]:
        print(f"infer. cpu : {env['inference_host'].get('cpu_model')}")
        print(f"infer. ram : {env['inference_host'].get('ram_total')}")
    print(f"git        : {env['code']['git_commit']} "
          f"{'(dirty)' if env['code']['git_dirty'] else ''}")
    print("models:")
    missing = []
    for m, d in env["models"].items():
        if not d["present"]:
            missing.append(m)
        print(f"  {m:<16} present={d['present']} digest={d['digest']} "
              f"ctx={d['context_length']} quant={d['quantization_level']}")
    print(f"\nwritten: {a.out}")
    if not env["gpu"]["nvidia_smi"]:
        print("WARNING: no GPU recorded. If Ollama runs on Windows, run "
              "controller/capture_host_env.ps1 there.", file=sys.stderr)
    if missing:
        print(f"MISSING MODELS: {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
