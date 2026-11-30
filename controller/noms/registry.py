"""Model registry and campaign planner (Sections 11, 12, 47, 59).

Centralised metadata: no `if "tev" in model_name` scattered through the code.
The planner expands a profile into one row per run and rejects invalid
combinations BEFORE anything starts Mininet.
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence
import csv, hashlib, json

# repetition index -> seed. Fixed, never derived from time/pid/hostname, and
# identical across models/strategies/serializations so that the same
# repetition sees the same traffic realization (Sec. 47.2).
SEED_FOR_REPETITION: Dict[int, int] = {1: 42, 2: 43, 3: 44}

STRATEGIES = ("SO", "SW_N3", "SW_N5")


@dataclass(frozen=True)
class ModelSpec:
    tag: str
    backend: str                  # "ollama_chat" | "systemone"
    model_class: str              # "generative" | "decision"
    serializations: Sequence[str]
    min_ollama: str = "0.0.0"
    context_tokens: int = 0       # 0 = unknown/not declared
    think: Optional[bool] = None  # None = "think" is not sent to Ollama


REGISTRY: Dict[str, ModelSpec] = {
    # decision models -- System One, no AF/RF
    "tev1:4b":      ModelSpec("tev1:4b", "systemone", "decision", ("NA",),
                              min_ollama="0.35.0", context_tokens=2050),
    "tev1:0.8b":    ModelSpec("tev1:0.8b", "systemone", "decision", ("NA",),
                              min_ollama="0.35.0", context_tokens=2050),
    "nimble:9b":    ModelSpec("nimble:9b", "systemone", "decision", ("NA",),
                              min_ollama="0.35.0", context_tokens=8192),
}
for _t in ("gemma3:4b", "llama3.2:3b", "qwen2.5:1.5b", "qwen2.5:3b",
           "qwen3.5:2b", "qwen3.5:4b", "ministral-3:3b", "granite4:3b"):
    # Qwen 3.5 reasons by default and spends the whole num_predict budget on
    # hidden thinking, returning empty content. Must be declared in the paper.
    REGISTRY[_t] = ModelSpec(_t, "ollama_chat", "generative", ("AF", "RF"),
                             think=False if _t.startswith("qwen3.5:") else None)

# Tev1 is the binding context constraint of the design: the SAME payload goes
# to both decision models, so the smallest declared context governs.
SYSTEMONE_CONTEXT_LIMIT = min(
    m.context_tokens for m in REGISTRY.values()
    if m.backend == "systemone" and m.context_tokens)


def spec(tag: str) -> ModelSpec:
    try:
        return REGISTRY[tag]
    except KeyError:
        raise ValueError(f"model {tag!r} is not in the registry; "
                         f"add it there rather than special-casing") from None


def think_setting(tag: str) -> Optional[bool]:
    """Ollama "think" value for a model; None for unregistered models."""
    return REGISTRY[tag].think if tag in REGISTRY else None


# Models evaluated in the paper. Swap this list to regenerate with newer
# models; every sentence in Results that names a model must then be updated.
# Generative models for the regenerated campaign. The published figures used
# gemma3:4b, llama3.2:3b, qwen2.5:1.5b and qwen2.5:3b; swapping this list is a
# one-line change here, but every sentence in Results that names a model must
# then be rewritten.
PAPER_MODELS = ["qwen3.5:2b", "qwen3.5:4b", "ministral-3:3b", "granite4:3b"]
# Superseded set from the submitted version, kept for reference only:
#   ["gemma3:4b", "llama3.2:3b", "qwen2.5:1.5b", "qwen2.5:3b"]
DECISION_MODELS = ["tev1:4b", "nimble:9b"]

STABLE_SCENARIOS = ["A_elephant_only", "B_mice_only", "C_mixed"]
TEMPORAL_SCENARIOS = ["D_burst_short", "E_sequential", "F_alternating"]

PROFILES: Dict[str, dict] = {
    # Sec. 8 — stable scenarios: State-Only only, but ALL SIX models.
    # Generative: 3 scenarios x 4 models x 2 serializations x 3 reps = 72
    "generative_stable": {
        "models": PAPER_MODELS,
        "scenarios": STABLE_SCENARIOS,
        "strategies": ["SO"],
        "serializations": ["AF", "RF"],
        "repetitions": 3,
    },
    # Decision models: 3 scenarios x 2 models x 3 reps = 18
    "decision_stable": {
        "models": DECISION_MODELS,
        "scenarios": STABLE_SCENARIOS,
        "strategies": ["SO"],
        "repetitions": 3,
    },
    # Sec. 8 — temporal scenarios: the three strategies.
    # Generative: 3 x 4 x 2 x 3 x 3 = 216
    "generative_temporal": {
        "models": PAPER_MODELS,
        "scenarios": TEMPORAL_SCENARIOS,
        "strategies": list(STRATEGIES),
        "serializations": ["AF", "RF"],
        "repetitions": 3,
    },
    # Decision models: 3 x 2 x 3 x 3 = 54
    "decision_models_temporal": {
        "models": DECISION_MODELS,
        "scenarios": TEMPORAL_SCENARIOS,
        "strategies": list(STRATEGIES),
        "repetitions": 3,
    },
}
# 72 + 18 + 216 + 54 = 360
PROFILES["paper_figures"] = {"union_of": ["generative_stable",
                                          "decision_stable",
                                          "generative_temporal",
                                          "decision_models_temporal"]}
PROFILES["paper_all"] = PROFILES["paper_figures"]
EXPECTED_TOTAL_RUNS = 360


def _sanitize(x: str) -> str:
    return x.replace("/", "_").replace(":", "_").replace(".", "_")


def run_id(campaign: str, model: str, strategy: str, ser: str,
           scenario: str, rep: int) -> str:
    return (f"{campaign}__{_sanitize(model)}__{strategy}__{ser}__"
            f"{scenario}__r{rep:02d}")


def expand(profile_name: str, campaign_id: str,
           environment_fingerprint: str = "", config_hash: str = "") -> List[dict]:
    """Expand a profile into one row per run, rejecting invalid combinations."""
    prof = PROFILES[profile_name]
    if "union_of" in prof:
        rows: List[dict] = []
        for sub in prof["union_of"]:
            rows += expand(sub, campaign_id, environment_fingerprint, config_hash)
        seen = set()
        for r in rows:
            if r["run_id"] in seen:
                raise ValueError(f"duplicate run_id in union: {r['run_id']}")
            seen.add(r["run_id"])
        return rows

    rows = []
    for model in prof["models"]:
        ms = spec(model)
        sers = prof.get("serializations", ms.serializations)
        for ser in sers:
            # Sec. 10: decision models never get AF/RF; generative always do.
            if ms.backend == "systemone" and ser != "NA":
                raise ValueError(
                    f"invalid combination: {model} is a decision model and "
                    f"cannot use serialization {ser!r}")
            if ms.backend == "ollama_chat" and ser not in ("AF", "RF"):
                raise ValueError(
                    f"invalid combination: {model} is generative and requires "
                    f"AF or RF, got {ser!r}")
            for scenario in prof["scenarios"]:
                for strategy in prof["strategies"]:
                    for rep in range(1, prof["repetitions"] + 1):
                        seed = SEED_FOR_REPETITION[rep]
                        rows.append({
                            "run_id": run_id(campaign_id, model, strategy,
                                             ser, scenario, rep),
                            "model": model,
                            "model_class": ms.model_class,
                            "backend": ms.backend,
                            "strategy": strategy,
                            "serialization": ser,
                            "scenario": scenario,
                            "repetition": rep,
                            "seed": seed,
                            "environment_fingerprint": environment_fingerprint,
                            "config_hash": config_hash,
                        })
    ids = [r["run_id"] for r in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate run_id in expansion")
    return rows


def write_manifest(rows: List[dict], path: str) -> int:
    cols = ["run_id", "model", "model_class", "backend", "strategy",
            "serialization", "scenario", "repetition", "seed",
            "environment_fingerprint", "config_hash"]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    return len(rows)
