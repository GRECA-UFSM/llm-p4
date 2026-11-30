#!/usr/bin/env python3
"""Figure 1 -- LLM-assisted network control loop (IEEE two-column, 0.88\textwidth).

Design constraints encoded here:
  * State-Only and Sliding Window are ALTERNATIVES: stacked transversally to the
    left-to-right flow and converging on a single junction, with an explicit
    "or". A pipeline reading is therefore not available to the eye.
  * The Controller sits physically between the switch and the LLM, so no line
    can be misread as an LLM->switch channel.
  * Candidate Action terminates on Output Validation specifically, and
    P4Runtime Update leaves from the same box, making validation in-line
    between inference and enforcement rather than optional.
  * Grayscale-safe: no meaning is carried by hue alone (fills differ in value,
    borders differ in weight).
"""
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, Rectangle, FancyArrowPatch

# ---- typography / vector output -------------------------------------------
plt.rcParams.update({
    "pdf.fonttype": 42,        # embed TrueType (IEEE-safe)
    "ps.fonttype": 42,
    "svg.fonttype": "none",
    "font.family": "sans-serif",
    "font.sans-serif": ["DejaVu Sans"],
    "mathtext.fontset": "dejavusans",
})

W, H = 112.0, 53.0
FIG_W = 6.30                                   # inches ~= 0.88 * IEEE textwidth
fig, ax = plt.subplots(figsize=(FIG_W, FIG_W * H / W))
ax.set_xlim(0, W); ax.set_ylim(0, H)
ax.set_aspect("equal"); ax.axis("off")

INK   = "#1a1a1a"
MAIN  = "#f4f4f4"    # major components
SUB   = "#ffffff"    # internal functions
ALT   = "#ccd9e9"    # the two context strategies (most prominent internal part)
TOK   = "#ffffff"

FS_MAIN, FS_SUB, FS_ARR, FS_TOK = 8.0, 7.0, 6.5, 7.0


def box(x0, y0, x1, y1, fc, lw, ls="-", r=0.6, z=2):
    p = FancyBboxPatch((x0, y0), x1 - x0, y1 - y0,
                       boxstyle=f"round,pad=0,rounding_size={r}",
                       linewidth=lw, edgecolor=INK, facecolor=fc,
                       linestyle=ls, zorder=z)
    ax.add_patch(p); return p


def txt(x, y, s, fs=FS_SUB, w="normal", st="normal", z=5, ha="center", va="center"):
    ax.text(x, y, s, fontsize=fs, ha=ha, va=va, color=INK,
            fontweight=w, fontstyle=st, zorder=z)


def arrow(pts, label=None, lx=None, ly=None, lrot=0, lfs=FS_ARR, lw=1.1, z=4):
    """Polyline arrow through pts, head on the last segment."""
    for a, b in zip(pts[:-1], pts[1:-1]):
        ax.plot([a[0], b[0]], [a[1], b[1]], color=INK, lw=lw,
                solid_capstyle="round", zorder=z)
    ax.add_patch(FancyArrowPatch(pts[-2], pts[-1], arrowstyle="-|>",
                                 mutation_scale=9, lw=lw, color=INK,
                                 shrinkA=0, shrinkB=0, zorder=z))
    if label:
        txt(lx, ly, label, fs=lfs, z=6)


# ============================ P4 SWITCH ====================================
box(4, 15, 28, 39, MAIN, 1.5)
txt(16, 36.4, "P4-Programmable", FS_MAIN, w="bold")
txt(16, 33.4, "Switch",          FS_MAIN, w="bold")
box(6, 25.5, 26, 30.5, SUB, 0.9); txt(16, 28.0, "Telemetry Extraction")
box(6, 17.5, 26, 22.5, SUB, 0.9); txt(16, 20.0, "Rule Enforcement")

# ============================ CONTROLLER ===================================
box(42, 4, 78, 46, MAIN, 1.5)
txt(60, 43.2, "Controller", FS_MAIN, w="bold")

# --- Context Construction (dashed: a selection stage, not a data store) ----
box(45, 19, 75, 40.5, "none", 0.9, ls=(0, (3, 2)))
txt(60, 38.6, "Context Construction", FS_SUB, w="bold")

# State-Only branch
box(46, 29, 66, 36.5, ALT, 1.2)
txt(56, 34.6, "State-Only", FS_SUB, w="bold")
box(53, 30.2, 59, 33.4, TOK, 0.8, r=0.3, z=3)
txt(56, 31.8, r"$T_{i}$", FS_TOK, z=5)

# mutual exclusion, placed exactly between the two alternatives
txt(56, 27.9, "or", FS_SUB, st="italic")

# Sliding Window branch
box(46, 19.5, 66, 27.0, ALT, 1.2)
txt(56, 25.1, "Sliding Window", FS_SUB, w="bold")
for cx, lab in ((49.6, r"$T_{i-2}$"), (56.0, r"$T_{i-1}$"), (62.4, r"$T_{i}$")):
    box(cx - 2.8, 20.3, cx + 2.8, 23.5, TOK, 0.8, r=0.3, z=3)
    txt(cx, 21.9, lab, FS_TOK, z=5)

# convergence of the two alternatives onto one outgoing context
ax.plot([66, 69.5, 69.5], [32.75, 32.75, 28.0], color=INK, lw=1.0, zorder=4)
ax.plot([66, 69.5, 69.5], [23.25, 23.25, 28.0], color=INK, lw=1.0, zorder=4)
ax.plot([69.5], [28.0], marker="o", ms=3.4, color=INK, zorder=5)

# --- Output Validation -----------------------------------------------------
box(46, 8, 70, 14.5, SUB, 1.1)
txt(58, 11.25, "Output Validation", FS_SUB, w="bold")

# ============================ LLM ==========================================
box(88, 21, 110, 35, MAIN, 1.5)
txt(99, 28.0, "LLM Inference", FS_MAIN, w="bold")

# ============================ FLOW =========================================
# 1. traffic in
arrow([(16, 47.5), (16, 39.3)], "Network Traffic", 16, 49.0)
# 2. telemetry report  (switch -> context construction)
arrow([(28, 32.2), (44.8, 32.2)], "Telemetry Report", 34.0, 33.6)
# 3-4. selected context leaves as the structured prompt
arrow([(69.5, 28.0), (87.8, 28.0)], None)
txt(83.0, 30.6, "Structured", FS_ARR); txt(83.0, 28.9, "Prompt", FS_ARR)
# 5. candidate action returns INTO output validation
arrow([(99, 20.8), (99, 11.25), (70.2, 11.25)], "Candidate Action", 85.0, 12.6)
# 6-7. only validated decisions become a P4Runtime update
arrow([(46, 11.25), (20, 11.25), (20, 14.8)], "P4Runtime Update", 33.5, 12.6)

fig.subplots_adjust(left=0, right=1, top=1, bottom=0)
OUT = os.path.dirname(os.path.abspath(__file__))
os.makedirs(OUT, exist_ok=True)
for ext in ("pdf", "svg", "png"):
    fig.savefig(os.path.join(OUT, f"architecture.{ext}"),
                dpi=400 if ext == "png" else None,
                bbox_inches="tight", pad_inches=0.02,
                transparent=(ext != "png"),
                facecolor="white" if ext == "png" else "none")
print(f"written: {OUT}/architecture.pdf / .svg / .png")
