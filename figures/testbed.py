#!/usr/bin/env python3
"""Experimental testbed figure (IEEE single column, ~8.5 cm).

Every element is taken from the implementation, not from the manuscript:
  topology     src/topologies/simple/topology.json   (h1, h2, h3 + switch s1)
  traffic      controller/scenarios.json             (h1 -> 10.0.2.2 = h2)
  telemetry    main_static_llm.p4 clone I2E session 500
               + mirror-cmds.txt "mirroring_add 500 3" -> port 3 -> s1-eth3
  collector    llm_controller.py  --iface default "s1-eth3"
  enforcement  Enforcer._cli -> simple_switch_CLI --thrift-port 9090
  inference    --ollama-url default http://10.0.2.2:11434  (HTTP)
"""
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch

plt.rcParams.update({
    "pdf.fonttype": 42, "ps.fonttype": 42, "svg.fonttype": "none",
        "font.family": "sans-serif",
    "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans"],
})

W, H = 100.0, 106.0
FIG_W = 3.35                                   # inches ~= 8.5 cm
fig, ax = plt.subplots(figsize=(FIG_W, FIG_W * H / W))
ax.set_xlim(0, W); ax.set_ylim(0, H); ax.set_aspect("equal"); ax.axis("off")

INK, MUT = "#1a1a1a", "#555555"
MAIN, SUB, HOST = "#f4f4f4", "#ffffff", "#ffffff"
FS_T, FS_S, FS_A, FS_N = 7.0, 5.8, 5.5, 5.0


def box(x0, y0, x1, y1, fc, lw, ls="-", r=0.6, ec=INK, z=2):
    ax.add_patch(FancyBboxPatch((x0, y0), x1 - x0, y1 - y0,
                 boxstyle=f"round,pad=0,rounding_size={r}", linewidth=lw,
                 edgecolor=ec, facecolor=fc, linestyle=ls, zorder=z))


def txt(x, y, s, fs=FS_S, w="normal", st="normal", c=INK, ha="center",
        va="center", z=6):
    ax.text(x, y, s, fontsize=fs, ha=ha, va=va, color=c, fontweight=w,
            fontstyle=st, zorder=z)


def arrow(p0, p1, ls="-", lw=1.0, ms=8, z=4):
    ax.add_patch(FancyArrowPatch(p0, p1, arrowstyle="-|>", mutation_scale=ms,
                 lw=lw, color=INK, linestyle=ls, shrinkA=0, shrinkB=0, zorder=z))


# ---- deployment boundary: everything inside is ONE machine ----------------
box(1.0, 26.5, 99.0, 102.5, "none", 0.8, ls=(0, (4, 2.5)), ec=MUT)
txt(3.0, 100.4, "Emulation host (single machine)", FS_N, st="italic", c=MUT,
    ha="left")

# ---- Mininet emulated network --------------------------------------------
box(2.5, 65.0, 97.5, 97.5, "none", 0.7, ls=(0, (1, 1.6)), ec=MUT)
txt(4.5, 95.6, "Mininet namespaces", FS_N, st="italic", c=MUT, ha="left")

box(5, 74, 23, 88, HOST, 1.0)                       # h1
txt(14, 84.0, "h1", FS_T, w="bold")
txt(14, 78.6, "Traffic\nSource", FS_S)

box(34, 68, 66, 93, MAIN, 1.4)                      # s1
txt(50, 89.6, "BMv2 P4 Switch", FS_T, w="bold")
txt(50, 85.6, "(s1)", FS_N, c=MUT)
box(36, 79.4, 64, 83.6, SUB, 0.7); txt(50, 81.5, "P4 Program", FS_S)
box(36, 74.2, 64, 78.4, SUB, 0.7); txt(50, 76.3, "Telemetry", FS_S)
box(36, 69.0, 64, 73.2, SUB, 0.7); txt(50, 71.1, "Rule Enforcement", FS_S)

box(77, 74, 95, 88, HOST, 1.0)                      # h2
txt(86, 84.0, "h2", FS_T, w="bold")
txt(86, 78.6, "Traffic\nSink", FS_S)

# data path: solid, heavier
arrow((23.3, 81), (33.7, 81), lw=1.5, ms=9)
arrow((66.3, 81), (76.7, 81), lw=1.5, ms=9)
txt(27.8, 85.2, "Network\nTraffic", FS_A)

# ---- Controller ----------------------------------------------------------
box(11, 30, 89, 52, MAIN, 1.4)
txt(50, 48.6, "Controller Process", FS_T, w="bold")
box(13.5, 32.0, 37.0, 45.0, SUB, 0.7); txt(25.25, 38.5, "Telemetry\nProcessing", FS_S)
box(38.5, 32.0, 61.5, 45.0, SUB, 0.7); txt(50.0, 38.5, "Context /\nPrompt", FS_S)
box(63.0, 32.0, 86.5, 45.0, SUB, 0.7); txt(74.75, 38.5, "Validation", FS_S)

# telemetry path: dashed (control/telemetry), switch -> controller
arrow((40, 67.7), (40, 52.3), ls=(0, (3.2, 2)), lw=1.0)
txt(37.5, 62.0, "Telemetry Report (10 s)", FS_A, ha="right")
txt(37.5, 58.4, "clone \u2192 s1-eth3", FS_N, c=MUT, ha="right")

# enforcement path, controller -> switch
arrow((60, 52.3), (60, 67.7), ls=(0, (3.2, 2)), lw=1.0)
txt(62.5, 63.4, "Rule update", FS_A, ha="left")
txt(62.5, 59.8, "simple_switch_CLI", FS_N, c=MUT, ha="left")
txt(62.5, 56.6, "(Thrift :9090)", FS_N, c=MUT, ha="left")

# ---- Local inference host ------------------------------------------------
box(11, 2, 89, 20, MAIN, 1.4)
txt(50, 16.4, "Local Inference Host", FS_T, w="bold")
txt(50, 11.8, "Ollama 0.40.15  |  Local LLM", FS_S)
txt(50, 7.2, "RTX 5070 Ti  |  i5-14600KF", FS_N, c=MUT)
txt(50, 4.1, "128 GB RAM", FS_N, c=MUT)

arrow((30, 29.7), (30, 20.3), ls=(0, (3.2, 2)), lw=1.0)
txt(27.5, 24.0, "Structured Prompt", FS_A, ha="right")
arrow((70, 20.3), (70, 29.7), ls=(0, (3.2, 2)), lw=1.0)
txt(72.5, 24.0, "Candidate Action", FS_A, ha="left")
txt(50, 24.0, "HTTP", FS_N, st="italic", c=MUT)

fig.subplots_adjust(left=0, right=1, top=1, bottom=0)
OUT = os.path.dirname(os.path.abspath(__file__))
os.makedirs(OUT, exist_ok=True)
fig.savefig(os.path.join(OUT, "testbed.pdf"), bbox_inches="tight",
            pad_inches=0.02, transparent=True)
fig.savefig(os.path.join(OUT, "testbed.png"), dpi=400, bbox_inches="tight",
            pad_inches=0.02, facecolor="white")
print(f"written: {OUT}/testbed.pdf / .png")
