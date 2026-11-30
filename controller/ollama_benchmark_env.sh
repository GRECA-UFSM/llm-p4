#!/bin/bash
# ollama_benchmark_env.sh — Ollama server configuration for controlled LLM-P4 experiments
#
# Usage:
#   source ollama_benchmark_env.sh   # set env vars
#   ollama serve                     # start server with benchmark settings
#
# Based on analysis of Ollama server logs on Apple M4 MacBook Air.
# Key findings:
#   - Metal GPU: OK, 100% layers offloaded, Flash Attention auto-enabled
#   - Default n_ctx was 1024 (too low for policy+telemetry prompts)
#   - Multiple models kept loaded simultaneously (contaminates latency)
#   - DeepSeek R1 Distill Qwen 1.5B: tokenizer warning (eos/eog mismatch)

# === CRITICAL: One model at a time for fair benchmarking ===
# Prevents VRAM contention and warm-state contamination between models.
# Default (0) keeps all recently used models loaded; we want strict isolation.
export OLLAMA_MAX_LOADED_MODELS=1

# === Keep-alive: short for batch runs, longer for interactive ===
# For run_batch.py (model switching between scenarios): use 30s or 0
# For single-model debugging: 5m is fine
export OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-30s}"

# === Single-request parallelism for deterministic latency ===
# Increasing this does NOT help single-user throughput; it increases variance.
export OLLAMA_NUM_PARALLEL=1

# === Flash Attention: leave auto (already enabled on M4) ===
# The runner auto-detects and enables it. Setting true explicitly is harmless.
# export OLLAMA_FLASH_ATTENTION=true

# === Recommended n_ctx values (set per-request, not server-wide) ===
# These are passed via --num-ctx in run_experiment.py / run_batch.py:
#   1024: too small, truncates system prompt examples (v13 default — caused issues)
#   2048: safe for current prompt sizes (~800-1200 tokens typical)  ← NEW DEFAULT
#   4096: headroom for future multi-flow telemetry or longer policy
# The server-level OLLAMA_NUM_CTX is NOT set here; per-request override is preferred.

echo "=== Ollama Benchmark Environment ==="
echo "  OLLAMA_MAX_LOADED_MODELS = $OLLAMA_MAX_LOADED_MODELS"
echo "  OLLAMA_KEEP_ALIVE        = $OLLAMA_KEEP_ALIVE"
echo "  OLLAMA_NUM_PARALLEL      = $OLLAMA_NUM_PARALLEL"
echo ""
echo "  Recommended models for LLM-P4 experiments:"
echo "    qwen2.5:3b     — current baseline, good JSON compliance"
echo "    phi3            — 3.8B, SWA warning (minor), strong reasoning"
echo "    llama3.2:3b     — Meta latest, worth testing"
echo "    gemma2:2b       — smallest candidate, latency reference"
echo "    qwen2.5:7b      — upper bound quality check"
echo ""
echo "  NOT recommended as primary:"
echo "    deepseek-r1:1.5b — tokenizer eos/eog warning, risky for JSON stop"
echo ""
echo "Start server with: ollama serve"
