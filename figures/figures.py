#!/usr/bin/env python3
"""Result figures, regenerated from campaign_agg_2.csv.

Aggregation for bar/latency values: POOLED (decision-weighted) across the three
temporal scenarios and the repeated runs. This is not a free choice -- pooling
reads only the canonical pipeline (Sec. 6/14). Historical note: an earlier
version reproduced a pooled D+E+F table from the previous campaign (
SW_N3 0.930, SW_N5 0.886), whereas an unweighted mean across runs does not.
Phase accuracy in Fig. 2(b): unweighted mean across configurations and runs,
which is what reproduces the supplied phase cross-checks.
Nothing is interpolated, smoothed or reconstructed.
"""
import csv
import os
import sys, json, statistics as st
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from matplotlib.lines import Line2D

plt.rcParams.update({
    "pdf.fonttype": 42, "ps.fonttype": 42, "svg.fonttype": "none",
    "font.family": "sans-serif", "font.sans-serif": ["DejaVu Sans"],
    "axes.linewidth": 0.7, "xtick.major.width": 0.7, "ytick.major.width": 0.7,
    "xtick.labelsize": 6.5, "ytick.labelsize": 6.5, "axes.labelsize": 7.5,
    "legend.fontsize": 6.5, "legend.frameon": False,
})

import argparse as _ap
_p = _ap.ArgumentParser()
_p.add_argument("--src", default="analysis/figure_input.csv",
                help="figure_input.csv, derived from "
                     "canonical_analysis.csv by controller/analysis.py. "
                     "Figures must not read any other aggregate.")
_p.add_argument("--out", default="figures")
_a, _ = _p.parse_known_args()
SRC = _a.src
# Create the output directory: savefig does not, and failing only at the
# final write wastes the whole run.
os.makedirs(_a.out, exist_ok=True)
OUT = _a.out
def short_label(tag):
    """Two-line label: family above, size below. Works for any model tag."""
    fam, _, size = tag.partition(":")
    return f"{fam}\n{size}" if size else fam

def _panels(rws):
    """(serialization, models) per panel, in a fixed order.

    AF and RF as in the paper; a third panel appears only when decision
    models (serialization NA) are present in the campaign.
    """
    out = []
    for ser in ("AF", "RF", "NA"):
        ms = sorted({r["model"] for r in rws if r["serialization"] == ser})
        if ms:
            out.append((ser, ms))
    return out

PANEL_TITLE = {"AF": "AF (Action-First)", "RF": "RF (Reason-First)",
               "NA": "NA (decision models)"}
_LINE_STYLES = ["-", "--", ":", "-.", (0, (3, 1, 1, 1)), (0, (5, 2)),
                (0, (1, 1)), (0, (4, 1, 1, 1, 1, 1))]


def MLS_FOR(tag):
    """Stable, grayscale-safe line style per model, assigned by sorted order."""
    order = sorted({r["model"] for r in rows})
    return _LINE_STYLES[order.index(tag) % len(_LINE_STYLES)]


PHASES = ["mice_1", "elephant_1_warmup", "elephant_1", "mice_2",
          "elephant_2_warmup", "elephant_2", "mice_3", "recovery"]
PHLAB = ["Mice 1", "Elephant 1\nwarm-up", "Elephant 1", "Mice 2",
         "Elephant 2\nwarm-up", "Elephant 2", "Mice 3", "Recovery"]

# consistent encodings across every figure
C_OK, C_FP, C_FN = "#e9e9e9", "#9e9e9e", "#4a4a4a"
H_OK, H_FP, H_FN = "", "///", "xxx"
STRAT = {"SO":    dict(fc="#ffffff", mk="o", hatch=""),
         "SW_N3": dict(fc="#9e9e9e", mk="s", hatch="///"),
         "SW_N5": dict(fc="#4a4a4a", mk="^", hatch="xxx")}
# Line styles are assigned from the data, so the current six models
# (granite4:3b, ministral-3:3b, qwen3.5:2b, qwen3.5:4b, tev1:4b, nimble:9b)
# need no hardcoded table and a change of model set needs no edit here.
_LEGACY_MLS_REMOVED = True

if not os.path.exists(SRC):
    sys.exit(f"aggregate not found: {SRC}\n"
             f"produce it first:\n"
             f"  python3 controller/compute_sw_metrics.py "
             f"results/<campaign>/* --agg-csv {SRC}")
rows = [r for r in csv.DictReader(open(SRC))
        if r["scenario"] in ("D_burst_short", "E_sequential", "F_alternating")]
# Sections V-B/C/D compare the strategies over the SAME scenario population
# (Burst, Sequential, Alternating), exactly as the paper states.
for x in rows:
    x["n"] = int(x["n_decisions"]); x["acc"] = float(x["overall_accuracy"])
    x["fp"] = float(x["fp_rate"]); x["fn"] = float(x["fn_rate"])
    x["lat"] = float(x["latency_mean_ms"])


def sel(strat, model, ser, scen=None):
    return [x for x in rows if x["strategy"] == strat
            and x["model"] == model and x["serialization"] == ser
            and (scen is None or x["scenario"] == scen)]


MISSING = []


def pooled(g, label=""):
    """Decision-weighted pooling. Returns None for an empty cell.

    A cell can legitimately be empty: runs excluded as invalid, or a partial
    campaign. Dividing by zero here would crash the whole figure after a long
    run, so the cell is reported and skipped instead.
    """
    n = sum(x["n"] for x in g)
    if n == 0:
        if label:
            MISSING.append(label)
        return None
    return (sum(x["acc"] * x["n"] for x in g) / n,
            sum(x["fp"] * x["n"] for x in g) / n,
            sum(x["fn"] * x["n"] for x in g) / n,
            sum(x["lat"] * x["n"] for x in g) / n / 1000.0)


def stack(ax, x, a, fp, fn, w):
    ax.bar(x, a, w, color=C_OK, edgecolor="black", lw=0.6, zorder=3)
    ax.bar(x, fp, w, bottom=a, color=C_FP, edgecolor="black", lw=0.6,
           hatch=H_FP, zorder=3)
    ax.bar(x, fn, w, bottom=a + fp, color=C_FN, edgecolor="black", lw=0.6,
           hatch=H_FN, zorder=3)


LEG3 = [Patch(fc=C_OK, ec="black", lw=0.6, label="Correct"),
        Patch(fc=C_FP, ec="black", lw=0.6, hatch=H_FP, label="False Positive"),
        Patch(fc=C_FN, ec="black", lw=0.6, hatch=H_FN, label="False Negative")]

# =====================================================================
# FIGURE 1 -- State-Only vs SW_N3
# =====================================================================
_pn = _panels(rows)
fig, axes = plt.subplots(1, len(_pn), sharey=True,
                         figsize=(6.44, 2.5),
                         gridspec_kw={"width_ratios": [len(m) for _, m in _pn]})
axes = [axes] if len(_pn) == 1 else list(axes)
# annotate only the single strongest SW_N3 result, as before
_cand = [(m, ser) for ser, ms in _pn for m in ms]
def _acc(k):
    p = pooled(sel("SW_N3", k[0], k[1]))
    return p[0] if p else -1
best = max(_cand, key=_acc) if _cand else (None, None)
for _pi, (ax, (ser, _ms)) in enumerate(zip(axes, _pn)):
    ticks = []
    for i, m in enumerate(_ms):
        for j, stg in enumerate(("SO", "SW_N3")):
            _p = pooled(sel(stg, m, ser), f"fig3 {m}/{ser}/{stg}")
            xp = i * 1.05 + j * 0.40
            if _p is None:
                ax.text(xp, 0.5, "no data", ha="center", va="center",
                        fontsize=5, rotation=90, color="0.5")
            else:
                a, fp, fn, _ = _p
                stack(ax, xp, a, fp, fn, 0.37)
            ax.text(xp, -0.035, "SO" if stg == "SO" else "SW$_{N3}$",
                    ha="center", va="top", fontsize=5.8, rotation=90)
            if (m, ser) == best and stg == "SW_N3":
                ax.text(xp, a - 0.025, f"{a:.2f}", ha="center", va="top",
                        fontsize=6.0, fontweight="bold")
        ticks.append(i * 1.05 + 0.20)
    ax.set_xticks(ticks)
    ax.set_xticklabels([short_label(m) for m in _ms], fontsize=6.5)
    ax.tick_params(axis="x", length=0, pad=21)
    ax.set_ylim(0, 1.0)
    ax.set_xlim(-0.34, (len(_ms) - 1) * 1.05 + 0.74)
    ax.set_title(f"({'abc'[_pi]}) {PANEL_TITLE[ser]}",
                 fontsize=7.5, pad=3)
    ax.spines[["top", "right"]].set_visible(False)
axes[0].set_ylabel("Proportion of decisions")
axes[0].set_yticks([0, .25, .5, .75, 1.0])
axes[0].set_yticklabels(["0", "0.25", "0.50", "0.75", "1.00"])
axes[min(1, len(axes) - 1)].legend(
               handles=LEG3, loc="lower center",
               bbox_to_anchor=((-0.09 if len(axes) > 1 else 0.5), 1.13),
               ncol=3, columnspacing=1.4, handlelength=1.5, handleheight=1.0)
fig.subplots_adjust(top=0.78, bottom=0.20, wspace=0.08)
fig.savefig(f"{OUT}/stateonly-sw3.pdf", bbox_inches="tight", pad_inches=0.02)
fig.savefig(f"{OUT}/stateonly-sw3.png", dpi=400, bbox_inches="tight",
            pad_inches=0.02, facecolor="white")
plt.close(fig)

# =====================================================================
# FIGURE 2 -- SW_N3 vs SW_N5: aggregate outcome + phase location
# =====================================================================
# every model/serialization present, decision models included
cfgs = [(m, ser) for ser, ms in _panels(rows) for m in ms]
fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(6.44, 4.05),
                               gridspec_kw={"height_ratios": [1.0, 1.05]})

# (a) overall quality over D + E + F
ticks = []
for i, (m, s) in enumerate(cfgs):
    for j, stg in enumerate(("SW_N3", "SW_N5")):
        _p4 = pooled(sel(stg, m, s), f"fig4 {m}/{s}/{stg}")
        if _p4 is None:
            continue
        a, fp, fn, _ = _p4
        xp = i * 1.05 + j * 0.40
        stack(ax1, xp, a, fp, fn, 0.37)
        ax1.text(xp, -0.035, "N3" if stg == "SW_N3" else "N5", ha="center",
                 va="top", fontsize=5.8)
    ticks.append(i * 1.05 + 0.20)
ax1.set_xticks(ticks)
ax1.set_xticklabels([f"{short_label(m)}\n{s}" for m, s in cfgs], fontsize=6.0)
ax1.tick_params(axis="x", length=0, pad=9)
# Sec. 6: derived from the data, not from the old configuration count.
ax1.set_ylim(0, 1.0)
ax1.set_xlim(-0.34, max(len(cfgs) - 1, 0) * 1.05 + 0.74)
ax1.set_ylabel("Proportion of\ndecisions")
ax1.set_yticks([0, .5, 1.0]); ax1.set_yticklabels(["0", "0.50", "1.00"])
ax1.spines[["top", "right"]].set_visible(False)
ax1.legend(handles=LEG3, loc="lower center", bbox_to_anchor=(0.5, 1.02),
           ncol=3, columnspacing=1.4, handlelength=1.5, handleheight=1.0)
ax1.set_title("(a)", loc="left", fontsize=7.5, fontweight="bold", pad=14)

# (b) where the loss happens, across F_alternating phases
fa = [x for x in rows if x["scenario"] == "F_alternating"]
xp = range(len(PHASES))
for k, (ph, lab) in enumerate(zip(PHASES, PHLAB)):      # shade elephant phases
    if ph.startswith("elephant") and "warmup" not in ph:
        ax2.axvspan(k - 0.5, k + 0.5, color="#ececec", zorder=0)
for stg in ("SW_N3", "SW_N5"):
    mu, sd = [], []
    for ph in PHASES:
        # A phase can be absent: F_alternating may not be in the data, or a
        # run was excluded. Plot a gap instead of crashing on an empty mean.
        v = []
        for x in fa:
            if x["strategy"] != stg:
                continue
            try:
                d = json.loads(x["accuracy_by_phase"] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if ph in d:
                v.append(d[ph])
        mu.append(st.mean(v) if v else float("nan"))
        sd.append(st.pstdev(v) if len(v) > 1 else 0.0)
    if all(x != x for x in mu):        # every phase missing for this strategy
        MISSING.append(f"fig4 phases/{stg}")
        continue
    ax2.plot(list(xp), mu, color="black", lw=1.0,
             ls="-" if stg == "SW_N3" else "--",
             marker=STRAT[stg]["mk"], ms=4.5, mfc=STRAT[stg]["fc"],
             mec="black", mew=0.7, zorder=3,
             label=stg.replace("_N", "$_{N") + "}$")
ax2.set_xticks(list(xp)); ax2.set_xticklabels(PHLAB, fontsize=6.0)
ax2.set_xlim(-0.5, len(PHASES) - 0.5); ax2.set_ylim(0.66, 1.045)
ax2.set_ylabel("Mean decision\naccuracy")
ax2.set_yticks([0.7, 0.8, 0.9, 1.0])
ax2.spines[["top", "right"]].set_visible(False)
if ax2.get_legend_handles_labels()[0]:
    ax2.legend(loc="lower left", ncol=2, handlelength=2.0)
ax2.set_title("(b)", loc="left", fontsize=7.5, fontweight="bold", pad=4)
fig.subplots_adjust(hspace=0.42, top=0.90, bottom=0.10)
fig.savefig(f"{OUT}/sw3-sw5.pdf", bbox_inches="tight", pad_inches=0.02)
fig.savefig(f"{OUT}/sw3-sw5.png", dpi=400, bbox_inches="tight",
            pad_inches=0.02, facecolor="white")
plt.close(fig)

# =====================================================================
# FIGURE 3 -- paired accuracy / latency trajectories
# =====================================================================
_pn5 = _panels(rows)
fig, axes = plt.subplots(1, len(_pn5), sharey=True,
                         figsize=(6.44, 2.75),
                         gridspec_kw={"width_ratios": [len(m) for _, m in _pn5]})
axes = [axes] if len(_pn5) == 1 else list(axes)
for _pi, (ax, (ser, _ms)) in enumerate(zip(axes, _pn5)):
    for m in _ms:
        pts = [pooled(sel(stg, m, ser), f"fig5 {m}/{ser}/{stg}")
               for stg in ("SO", "SW_N3", "SW_N5")]
        if any(p is None for p in pts):
            continue
        X = [p[3] for p in pts]; Y = [p[0] for p in pts]
        ax.plot(X, Y, color="black", lw=0.9, ls=MLS_FOR(m), zorder=2)
        for (x, y), stg in zip(zip(X, Y), ("SO", "SW_N3", "SW_N5")):
            ax.plot(x, y, marker=STRAT[stg]["mk"], ms=5.2,
                    mfc=STRAT[stg]["fc"], mec="black", mew=0.7, ls="none",
                    zorder=4)
    ax.set_xlabel("Mean controller-side cycle latency (s)")
    ax.set_xlim(0.4, len(("SO", "SW_N3", "SW_N5")) + 1.7)
    ax.set_ylim(0.44, 1.02)
    ax.set_title(f"({'abc'[_pi]}) {PANEL_TITLE[ser]}",
                 fontsize=7.5, pad=3)
    ax.spines[["top", "right"]].set_visible(False)
axes[0].set_ylabel("Decision accuracy")
# strategy encoding (markers) on the left panel, model encoding (line style)
# on the right panel: two small legends instead of overlapping inline labels
axes[0].legend(handles=[Line2D([], [], ls="none", marker=STRAT[k]["mk"], ms=5.2,
                               mfc=STRAT[k]["fc"], mec="black", mew=0.7,
                               label=k.replace("_N", "$_{N") + "}$"
                               if "_N" in k else k)
                        for k in ("SO", "SW_N3", "SW_N5")],
               loc="lower right", handletextpad=0.4, borderpad=0.3,
               labelspacing=0.35)
axes[-1].legend(handles=[Line2D([], [], color="black", lw=0.9,
                                ls=MLS_FOR(m), label=m)
                         for m in sorted({mm for _, ms in _pn5 for mm in ms})],
               loc="lower right", handlelength=2.4, handletextpad=0.5,
               borderpad=0.3, labelspacing=0.35)
fig.subplots_adjust(wspace=0.08)
fig.savefig(f"{OUT}/accuracy-latency.pdf", bbox_inches="tight", pad_inches=0.02)
fig.savefig(f"{OUT}/accuracy-latency.png", dpi=400, bbox_inches="tight",
            pad_inches=0.02, facecolor="white")
plt.close(fig)
if MISSING:
    print(f"WARNING: {len(MISSING)} empty cell(s) skipped — the campaign is "
          f"partial or some runs were excluded as invalid:")
    for x in sorted(set(MISSING)):
        print(f"  {x}")
print("figures written")
