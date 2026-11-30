#!/usr/bin/env python3
"""Temporal figures for the final methodology (Sec. 6 of the final patch).

Reads ONLY the canonical derived CSVs produced by controller/analysis.py, so
no figure can disagree with a table on denominators.

The script produces two figures:

  temporal-analysis
    A  per-scenario context comparison   D, E and F separately, SO/N3/N5
    B  macro-average                     equal weight per scenario
    C  E phases                          mice, elephant_warmup, sustained
    D  F phases                          oracle-aware, primary flow only

  f3-alignment-conflict
    A  AF generative models
    B  RF generative models
    C  purpose-built decision models

  The F3 figure plots the change in candidate accuracy relative to SO when
  recent traffic and the cumulative-policy oracle are aligned (x-axis) and
  when they conflict (y-axis). It exposes whether explicit history helps,
  hurts, or acts as a competing decision signal.

Per-scenario comes first on purpose: the micro-average lets F dominate by
sheer number of decisions, so it is reported as a secondary line in panel B
rather than as the headline.

    python3 figures/temporal_figures.py --in-dir analysis --out figures/out
"""
import argparse
import csv
import json
import os
import statistics
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt                               # noqa: E402
from matplotlib.lines import Line2D                           # noqa: E402

STRATS = ("SO", "SW_N3", "SW_N5")
SLABEL = {"SO": "SO", "SW_N3": "SW$_{N3}$", "SW_N5": "SW$_{N5}$"}
SMARK = {"SO": "o", "SW_N3": "s", "SW_N5": "^"}
SFILL = {"SO": "white", "SW_N3": "0.55", "SW_N5": "black"}
SCEN = ("D_burst_short", "E_sequential", "F_alternating")
SCEN_LABEL = {"D_burst_short": "D\nShort-flow\ntransient",
              "E_sequential": "E\nStable regime\ntransition",
              "F_alternating": "F\nRepeated-transition\nstress"}
E_PHASES = ("mice", "elephant_warmup", "sustained_elephant")
E_LABEL = {"mice": "Mice", "elephant_warmup": "Elephant\nwarm-up",
           "sustained_elephant": "Sustained\nelephant"}

MODEL_SHORT = {
    "granite4:3b": "Granite 3B",
    "ministral-3:3b": "Ministral 3B",
    "qwen3.5:2b": "Qwen3.5-2B",
    "qwen3.5:4b": "Qwen3.5-4B",
    "nimble:9b": "Nimble 9B",
    "tev1:4b": "Tev 4B",
}
F3_STRATS = ("SW_N3", "SW_N5")

plt.rcParams.update({
    "font.family": "serif", "font.size": 7.5, "axes.linewidth": 0.6,
    "xtick.labelsize": 6.8, "ytick.labelsize": 6.8,
    "legend.fontsize": 6.8, "legend.frameon": False,
})


def load(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def mean_of(rows, field):
    v = [fnum(r.get(field)) for r in rows]
    v = [x for x in v if x is not None]
    return statistics.mean(v) if v else None


def panel_per_scenario(ax, by_scen):
    """A: D, E and F side by side, one marker per strategy."""
    xs = range(len(SCEN))
    for stg in STRATS:
        ys = [by_scen.get((sc, stg)) for sc in SCEN]
        ax.plot([x for x, y in zip(xs, ys) if y is not None],
                [y for y in ys if y is not None],
                color="black", lw=0.9, ls="-", marker=SMARK[stg], ms=5,
                mfc=SFILL[stg], mec="black", mew=0.7, label=SLABEL[stg],
                zorder=3)
    ax.set_xticks(list(xs))
    ax.set_xticklabels([SCEN_LABEL[s] for s in SCEN], fontsize=6.4)
    ax.set_ylabel("Candidate accuracy")
    ax.set_title("(a) Per scenario", loc="left", fontsize=7.5,
                 fontweight="bold", pad=4)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(ncol=3, loc="lower left", handlelength=1.6)


def panel_macro(ax, macro_rows):
    """B: equal weight per scenario, with micro as a secondary marker."""
    models = sorted({r["model"] for r in macro_rows})
    if not models:
        ax.set_visible(False)
        return
    width = 0.26
    for i, stg in enumerate(STRATS):
        xs, ys, ms_ = [], [], []
        for k, m in enumerate(models):
            sub = [r for r in macro_rows
                   if r["model"] == m and r["strategy"] == stg]
            a = mean_of(sub, "macro_candidate_accuracy")
            mi = mean_of(sub, "micro_candidate_accuracy")
            if a is not None:
                xs.append(k + (i - 1) * width); ys.append(a); ms_.append(mi)
        ax.bar(xs, ys, width * 0.9, color=SFILL[stg], edgecolor="black",
               lw=0.6, label=SLABEL[stg], zorder=2)
        for x, mi in zip(xs, ms_):
            if mi is not None:
                # micro-average, reported but not the headline
                ax.plot([x], [mi], marker="_", ms=7, color="black",
                        mew=1.0, zorder=4)
    ax.set_xticks(range(len(models)))
    ax.set_xticklabels([m.replace(":", "\n") for m in models], fontsize=6.2)
    ax.set_ylabel("Macro-average accuracy")
    ax.set_title("(b) Macro-average over D/E/F (dash = micro)", loc="left",
                 fontsize=7.5, fontweight="bold", pad=4)
    ax.spines[["top", "right"]].set_visible(False)
    ax.set_ylim(0, 1.18)
    ax.legend(ncol=3, loc="upper center", handlelength=1.4,
              bbox_to_anchor=(0.5, 1.02))


def panel_phases(ax, rows, phases, labels, title, phase_field="phase"):
    xs = range(len(phases))
    drawn = 0
    for stg in STRATS:
        ys = []
        for ph in phases:
            sub = [r for r in rows
                   if r["strategy"] == stg and r.get(phase_field) == ph]
            ys.append(mean_of(sub, "candidate_accuracy"))
        if all(y is None for y in ys):
            continue
        drawn += 1
        ax.plot([x for x, y in zip(xs, ys) if y is not None],
                [y for y in ys if y is not None],
                color="black", lw=0.9, marker=SMARK[stg], ms=4.6,
                mfc=SFILL[stg], mec="black", mew=0.7, label=SLABEL[stg],
                zorder=3)
    ax.set_xticks(list(xs))
    ax.set_xticklabels(labels, fontsize=6.2)
    ax.set_ylabel("Candidate accuracy")
    ax.set_title(title, loc="left", fontsize=7.5, fontweight="bold", pad=4)
    ax.spines[["top", "right"]].set_visible(False)
    if drawn:
        ax.legend(ncol=3, loc="upper left", handlelength=1.6,
                  bbox_to_anchor=(0.0, 1.0))
    if drawn < len(STRATS):
        print(f"  WARNING: {title}: only {drawn}/3 strategies have data. "
              f"SO must be present in the final campaign.", file=sys.stderr)


def f3_points(rows, serialization):
    """Return paired context gains relative to SO for F alignment/conflict.

    Each point is one (model, strategy) pair. The x coordinate is the change
    in candidate accuracy for aligned decisions; y is the corresponding
    change for conflict decisions. Values are percentage points.
    """
    if serialization == "DECISION":
        subset = [r for r in rows
                  if (r.get("serialization") or "").strip() in ("", "NA")]
    else:
        subset = [r for r in rows if r.get("serialization") == serialization]

    models = sorted({r.get("model") for r in subset if r.get("model")})
    pts = []
    for model in models:
        mr = [r for r in subset if r.get("model") == model]
        base = {}
        for alignment in ("aligned", "conflict"):
            sr = [r for r in mr if r.get("strategy") == "SO"
                  and r.get("alignment") == alignment]
            base[alignment] = mean_of(sr, "candidate_accuracy")
        if base["aligned"] is None or base["conflict"] is None:
            continue

        for stg in F3_STRATS:
            cur = {}
            n_dec = {}
            for alignment in ("aligned", "conflict"):
                sr = [r for r in mr if r.get("strategy") == stg
                      and r.get("alignment") == alignment]
                cur[alignment] = mean_of(sr, "candidate_accuracy")
                n_dec[alignment] = sum(int(float(r.get("n_decisions") or 0))
                                       for r in sr)
            if cur["aligned"] is None or cur["conflict"] is None:
                continue
            pts.append({
                "model": model,
                "serialization": serialization,
                "strategy": stg,
                "delta_aligned_pp": 100.0 * (cur["aligned"] - base["aligned"]),
                "delta_conflict_pp": 100.0 * (cur["conflict"] - base["conflict"]),
                "aligned_accuracy": cur["aligned"],
                "conflict_accuracy": cur["conflict"],
                "so_aligned_accuracy": base["aligned"],
                "so_conflict_accuracy": base["conflict"],
                "aligned_n": n_dec["aligned"],
                "conflict_n": n_dec["conflict"],
            })
    return pts


def panel_f3(ax, pts, title):
    """Plot context gain in aligned vs conflict cases relative to SO."""
    ax.axhline(0, color="0.45", lw=0.7, ls="--", zorder=1)
    ax.axvline(0, color="0.45", lw=0.7, ls="--", zorder=1)

    # Lower-right is the characteristic F3 pattern: explicit history helps
    # when recent traffic reinforces the cumulative policy state but hurts
    # when the two disagree.
    xmin, xmax = -60, 60
    ymin, ymax = -50, 40
    ax.fill_between([0, xmax], ymin, 0, color="0.94", zorder=0)

    # Connect N3 and N5 of the same model; label the model once at the midpoint.
    by_model = {}
    for p in pts:
        by_model.setdefault(p["model"], {})[p["strategy"]] = p

    label_offsets = {
        "granite4:3b": (3, 3),
        "ministral-3:3b": (3, -8),
        "qwen3.5:2b": (-3, -8),
        "qwen3.5:4b": (3, 3),
        "nimble:9b": (3, 3),
        "tev1:4b": (3, -8),
    }

    for model, mp in by_model.items():
        if all(stg in mp for stg in F3_STRATS):
            p3, p5 = mp["SW_N3"], mp["SW_N5"]
            ax.plot([p3["delta_aligned_pp"], p5["delta_aligned_pp"]],
                    [p3["delta_conflict_pp"], p5["delta_conflict_pp"]],
                    color="0.70", lw=0.7, zorder=2)
            mx = (p3["delta_aligned_pp"] + p5["delta_aligned_pp"]) / 2
            my = (p3["delta_conflict_pp"] + p5["delta_conflict_pp"]) / 2
        else:
            pp = next(iter(mp.values()))
            mx, my = pp["delta_aligned_pp"], pp["delta_conflict_pp"]

        dx, dy = label_offsets.get(model, (3, 3))
        ax.annotate(MODEL_SHORT.get(model, model), (mx, my),
                    xytext=(dx, dy), textcoords="offset points",
                    fontsize=5.8, ha="left", va="bottom")

        for stg, pp in mp.items():
            ax.plot(pp["delta_aligned_pp"], pp["delta_conflict_pp"],
                    marker=SMARK[stg], ms=5.5, color="black",
                    mfc=SFILL[stg], mec="black", mew=0.7,
                    ls="None", zorder=3)

    ax.set_xlim(xmin, xmax)
    ax.set_ylim(ymin, ymax)
    ax.set_xlabel(r"$\Delta$ accuracy vs SO — aligned (pp)")
    ax.set_ylabel(r"$\Delta$ accuracy vs SO — conflict (pp)")
    ax.set_title(title, loc="left", fontsize=7.5, fontweight="bold", pad=4)
    ax.spines[["top", "right"]].set_visible(False)


def write_f3_csv(path, points):
    fields = [
        "model", "serialization", "strategy",
        "delta_aligned_pp", "delta_conflict_pp",
        "so_aligned_accuracy", "aligned_accuracy",
        "so_conflict_accuracy", "conflict_accuracy",
        "aligned_n", "conflict_n",
    ]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in points:
            w.writerow({k: row.get(k) for k in fields})


def make_f3_figure(rows, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    panels = [
        ("AF", "(a) Generative models — AF"),
        ("RF", "(b) Generative models — RF"),
        ("DECISION", "(c) Decision models"),
    ]
    all_points = []
    fig, axes = plt.subplots(1, 3, figsize=(7.15, 2.65), sharex=True, sharey=True)
    for ax, (serialization, title) in zip(axes, panels):
        pts = f3_points(rows, serialization)
        all_points.extend(pts)
        panel_f3(ax, pts, title)

    handles = [
        Line2D([0], [0], color="black", marker=SMARK[stg], ls="None", ms=5.5,
               mfc=SFILL[stg], mec="black", label=SLABEL[stg])
        for stg in F3_STRATS
    ]
    fig.legend(handles=handles, loc="upper center", ncol=2,
               bbox_to_anchor=(0.5, 1.02), frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.94), pad=0.7)
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(out_dir, f"f3-alignment-conflict.{ext}"),
                    bbox_inches="tight", pad_inches=0.02, dpi=300)
    plt.close(fig)
    write_f3_csv(os.path.join(out_dir, "f3-alignment-conflict.csv"), all_points)
    print(f"written: {out_dir}/f3-alignment-conflict.pdf")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--in-dir", default="analysis")
    p.add_argument("--out", default="figures/out")
    a = p.parse_args()
    os.makedirs(a.out, exist_ok=True)

    per = load(os.path.join(a.in_dir, "temporal_by_scenario.csv"))
    macro = load(os.path.join(a.in_dir, "temporal_macro.csv"))
    ephase = load(os.path.join(a.in_dir, "E_phase_analysis.csv"))
    fphase = load(os.path.join(a.in_dir, "F_phase_analysis.csv"))
    falign = load(os.path.join(a.in_dir, "F_alignment_analysis.csv"))
    if not per:
        sys.exit(f"missing {a.in_dir}/temporal_by_scenario.csv — run:\n"
                 f"  python3 controller/analysis.py results/<campaign> "
                 f"--out-dir {a.in_dir}")

    by_scen = {}
    for sc in SCEN:
        for stg in STRATS:
            sub = [r for r in per
                   if r["scenario"] == sc and r["strategy"] == stg]
            v = mean_of(sub, "candidate_accuracy")
            if v is not None:
                by_scen[(sc, stg)] = v

    fig, axes = plt.subplots(2, 2, figsize=(6.9, 5.0))
    panel_per_scenario(axes[0][0], by_scen)
    panel_macro(axes[0][1], macro)
    panel_phases(axes[1][0], ephase, E_PHASES,
                 [E_LABEL[p_] for p_ in E_PHASES],
                 "(c) E phases (oracle-aware)")
    fph = sorted({r.get("phase_oracle") or r.get("phase")
                  for r in fphase if r.get("phase_oracle") or r.get("phase")})
    panel_phases(axes[1][1], fphase, fph,
                 [x.replace("_", "\n") for x in fph],
                 "(d) F phases (primary flow)",
                 phase_field="phase_oracle" if any(
                     r.get("phase_oracle") for r in fphase) else "phase")
    fig.tight_layout(pad=0.8)
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(a.out, f"temporal-analysis.{ext}"),
                    bbox_inches="tight", pad_inches=0.02, dpi=300)
    plt.close(fig)
    print(f"written: {a.out}/temporal-analysis.pdf")

    if falign:
        make_f3_figure(falign, a.out)
    else:
        print(f"  WARNING: missing {a.in_dir}/F_alignment_analysis.csv; "
              "F3 figure not generated.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
