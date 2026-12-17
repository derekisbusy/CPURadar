#!/usr/bin/env python3
"""
analyze.py - compare cpu_radar CSV runs.

    python analyze.py runs/20261217-101500_phone.csv          # one 'session' file (ABAB blocks)
    python analyze.py runs/*_baseline.csv runs/*_metal.csv    # separate 'record' files
    python analyze.py runs/ --plot                            # every CSV in a folder, plus PNG plots

Statistics use only the standard library. --plot needs matplotlib (pip install matplotlib).

Rows inside one run are strongly autocorrelated (temperature drifts, background
tasks come and go), so a naive per-row t-test will call almost anything
"significant". This script instead averages each metric over segments
(the session blocks, or fixed time slices for separate runs), compares segment
means with a permutation test, and reports a noise floor: how much the baseline
differs from itself between its first and second half. An effect smaller than
the noise floor is not evidence of anything.
"""

import argparse
import csv
import glob
import math
import os
import random
import statistics
import sys

NON_METRIC = {"timestamp", "elapsed_s", "label", "block", "condition", "segment", "chunk_n"}
KEY_METRICS = ["ns_per_iter_mean", "ns_per_iter_min", "ns_per_iter_p99", "chunk_cv",
               "gap_count", "gap_total_ns", "gap_max_ns",
               "pc_Processor_Information_Processor_Frequency",
               "pc_Processor_Information_Processor_Performance",
               "pc_Processor_Information_Interrupts_sec", "temp_c_max", "other_cpu_pct",
               "wifi_bytes_sec", "wifi_signal_pct", "power_meter_mw"]


def load(path):
    with open(path, newline="") as fh:
        lines = [ln for ln in fh if not ln.startswith("#")]
    rows = list(csv.DictReader(lines))
    for r in rows:
        r["_file"] = os.path.basename(path)
    return rows


def to_float(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def expand(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += sorted(glob.glob(os.path.join(p, "*.csv")))
        else:
            out += sorted(glob.glob(p)) or [p]
    return out


def assign_groups(all_rows, files, segment_s):
    """Return rows with 'group' (baseline/test name) and 'segment' set."""
    conditions = {r.get("condition", "") for r in all_rows}
    if len(files) == 1 and {"baseline", "test"} <= conditions:
        label = all_rows[0].get("label", "test")
        for r in all_rows:
            r["group"] = "baseline" if r["condition"] == "baseline" else label
            r["segment"] = f"b{r['block']}"
        return all_rows, "session (alternating blocks)"
    if len(files) == 1 and len(conditions) > 2 and ("quiet" in conditions or "baseline" in conditions):
        for r in all_rows:  # drill: every condition against the quiet blocks
            r["group"] = "baseline" if r["condition"] in ("quiet", "baseline") else r["condition"]
            e = to_float(r.get("elapsed_s")) or 0.0
            r["segment"] = f"b{r['block']}:{int(e // segment_s)}"
        return all_rows, f"drill (each condition vs quiet blocks, {segment_s:.0f}s segments)"
    for r in all_rows:
        lab = r.get("label") or r["_file"]
        r["group"] = "baseline" if lab.lower().startswith("base") else lab
        e = to_float(r.get("elapsed_s")) or 0.0
        r["segment"] = f"{r['_file']}:{int(e // segment_s)}"
    return all_rows, f"separate runs ({segment_s:.0f}s segments)"


def segment_means(rows, metric):
    seg = {}
    for r in rows:
        v = to_float(r.get(metric))
        if v is not None:
            seg.setdefault(r["segment"], []).append(v)
    return [statistics.fmean(v) for v in seg.values() if v]


def perm_test(a, b, n=5000, seed=1):
    if len(a) < 2 or len(b) < 2:
        return float("nan")
    rng = random.Random(seed)
    obs = abs(statistics.fmean(a) - statistics.fmean(b))
    pool = a + b
    hits = 0
    for _ in range(n):
        rng.shuffle(pool)
        if abs(statistics.fmean(pool[:len(a)]) - statistics.fmean(pool[len(a):])) >= obs - 1e-12:
            hits += 1
    return (hits + 1) / (n + 1)


def cohens_d(a, b):
    if len(a) < 2 or len(b) < 2:
        return float("nan")
    sa, sb = statistics.variance(a), statistics.variance(b)
    sp = math.sqrt(((len(a) - 1) * sa + (len(b) - 1) * sb) / (len(a) + len(b) - 2))
    return (statistics.fmean(b) - statistics.fmean(a)) / sp if sp else float("nan")


def fmt(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "-"
    ax = abs(x)
    if ax >= 1e5:
        return f"{x:.3e}"
    if ax >= 100:
        return f"{x:.1f}"
    return f"{x:.4g}"


def compare(rows, metrics, baseline="baseline"):
    groups = sorted({r["group"] for r in rows} - {baseline})
    base_rows = [r for r in rows if r["group"] == baseline]
    if not base_rows:
        print("No baseline rows found. Label one run 'baseline' (or use the session command).")
        return []
    results = []
    for g in groups:
        test_rows = [r for r in rows if r["group"] == g]
        print(f"\n=== {baseline} vs {g} ===  ({len(base_rows)} vs {len(test_rows)} rows)")
        print(f"{'metric':52s} {'baseline':>11s} {g[:11]:>11s} {'diff%':>8s} {'d':>6s} "
              f"{'p(perm)':>8s} {'noise%':>8s}  verdict")
        for m in metrics:
            a = segment_means(base_rows, m)
            b = segment_means(test_rows, m)
            if len(a) < 2 or len(b) < 2:
                continue
            ma, mb = statistics.fmean(a), statistics.fmean(b)
            diff = (mb - ma) / ma * 100 if ma else float("nan")
            d = cohens_d(a, b)
            p = perm_test(a, b)
            # noise floor: baseline first half of segments vs second half
            half = len(a) // 2
            noise = float("nan")
            if half >= 1 and ma:
                noise = abs(statistics.fmean(a[half:]) - statistics.fmean(a[:half])) / ma * 100
            if p < 0.01 and (math.isnan(noise) or abs(diff) > 2 * noise):
                verdict = "DIFFERENT (check for confounds)"
            elif p < 0.05:
                verdict = "weak / maybe"
            else:
                verdict = "no evidence"
            print(f"{m[:52]:52s} {fmt(ma):>11s} {fmt(mb):>11s} {fmt(diff):>8s} {fmt(d):>6s} "
                  f"{fmt(p):>8s} {fmt(noise):>8s}  {verdict}")
            results.append((g, m, ma, mb, diff, d, p, noise, verdict))
        print(f"(segments: {len(segment_means(base_rows, metrics[0]))} baseline, "
              f"{len(segment_means(test_rows, metrics[0]))} {g})")
    return results


def plot(rows, metrics, outdir):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("\n--plot needs matplotlib:  pip install matplotlib")
        return
    groups = sorted({r["group"] for r in rows}, key=lambda g: (g != "baseline", g))
    palette = ["#4C72B0", "#DD8452", "#55A868", "#C44E52", "#8172B3", "#937860"]
    color = {g: palette[i % len(palette)] for i, g in enumerate(groups)}
    metrics = [m for m in metrics if any(to_float(r.get(m)) is not None for r in rows)][:8]
    if not metrics:
        return
    os.makedirs(outdir, exist_ok=True)

    # 1. time series, one panel per metric
    fig, axes = plt.subplots(len(metrics), 1, figsize=(11, 2.1 * len(metrics)), sharex=True)
    axes = [axes] if len(metrics) == 1 else axes
    files = sorted({r["_file"] for r in rows})
    offset, x_of = 0.0, {}
    for f in files:  # lay separate files end to end on the x axis
        es = [to_float(r["elapsed_s"]) or 0 for r in rows if r["_file"] == f]
        x_of[f] = offset
        offset += (max(es) if es else 0) + 5
    for ax, m in zip(axes, metrics):
        for g in groups:
            pts = [(x_of[r["_file"]] + (to_float(r["elapsed_s"]) or 0), to_float(r.get(m)))
                   for r in rows if r["group"] == g and to_float(r.get(m)) is not None]
            if pts:
                xs, ys = zip(*pts)
                ax.scatter(xs, ys, s=3, color=color[g], label=g, alpha=0.6, linewidths=0)
        ax.set_ylabel(m.replace("pc_Processor_Information_", "").replace("_", " "), fontsize=8)
        ax.tick_params(labelsize=7)
        ax.grid(alpha=0.2)
    axes[0].legend(markerscale=4, fontsize=8, loc="upper right")
    axes[-1].set_xlabel("seconds")
    fig.tight_layout()
    p1 = os.path.join(outdir, "timeseries.png")
    fig.savefig(p1, dpi=130)
    plt.close(fig)

    # 2. segment means per group (what the statistics actually compare)
    cols = 4
    nrows = math.ceil(len(metrics) / cols)
    fig, axes = plt.subplots(nrows, cols, figsize=(3.2 * cols, 2.8 * nrows), squeeze=False)
    for ax, m in zip(axes.flat, metrics):
        data = [segment_means([r for r in rows if r["group"] == g], m) for g in groups]
        ax.boxplot(data, showfliers=False)
        for i, (g, d) in enumerate(zip(groups, data), start=1):
            jitter = [i + (random.random() - 0.5) * 0.25 for _ in d]
            ax.scatter(jitter, d, s=10, color=color[g], zorder=3)
        ax.set_xticks(range(1, len(groups) + 1))
        ax.set_xticklabels(groups, fontsize=7, rotation=20)
        ax.set_title(m.replace("pc_Processor_Information_", "").replace("_", " "), fontsize=8)
        ax.tick_params(labelsize=7)
    for ax in list(axes.flat)[len(metrics):]:
        ax.axis("off")
    fig.tight_layout()
    p2 = os.path.join(outdir, "segments.png")
    fig.savefig(p2, dpi=130)
    plt.close(fig)
    print(f"\nPlots: {p1}\n       {p2}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Compare cpu_radar runs")
    ap.add_argument("paths", nargs="+", help="CSV files or folders")
    ap.add_argument("--segment", type=float, default=10, help="seconds per segment for separate runs")
    ap.add_argument("--all-metrics", action="store_true", help="test every numeric column")
    ap.add_argument("--plot", action="store_true", help="write PNG plots (needs matplotlib)")
    ap.add_argument("--plot-dir", default="plots")
    args = ap.parse_args(argv)

    files = expand(args.paths)
    if not files:
        print("No CSV files found.")
        return 1
    rows = []
    for f in files:
        rows += load(f)
    if not rows:
        print("Files are empty.")
        return 1
    rows, mode = assign_groups(rows, files, args.segment)
    numeric = [k for k in rows[0].keys()
               if k not in NON_METRIC and not k.startswith("_") and k != "group"
               and any(to_float(r.get(k)) is not None for r in rows)]
    metrics = numeric if args.all_metrics else \
        [m for m in KEY_METRICS if m in numeric] + \
        [m for m in numeric if m.startswith("pc_Thermal") or m.startswith("pc_Power")
         or m.startswith("pc_Energy") or m == "ps_cpu_freq_mhz"]

    print(f"Files: {', '.join(os.path.basename(f) for f in files)}")
    print(f"Mode: {mode}")
    print("diff% = test vs baseline;  d = effect size on segment means;  "
          "p(perm) = permutation test on segment means;\n"
          "noise% = baseline first-half vs second-half drift (an effect should clearly exceed it)")
    results = compare(rows, metrics)
    if results:
        hits = [r for r in results if r[-1].startswith("DIFFERENT")]
        print("\nSummary: " + (f"{len(hits)} metric(s) differ beyond noise: "
                               + ", ".join(f"{g}/{m}" for g, m, *_ in hits)
                               if hits else "nothing differs beyond the noise floor."))
        if hits:
            print("Before believing it: repeat with the session command, swap the order, and run a "
                  "'placebo' session (move your hand but place nothing). See README.")
    if args.plot:
        plot(rows, metrics, args.plot_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
