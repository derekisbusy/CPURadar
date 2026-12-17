#!/usr/bin/env python3
"""
detect.py - replay cpu_radar CSV logs through the category detectors.

    python detect.py runs/20261217-101500_drill.csv --plot
    python detect.py runs/                      # every log in a folder

For each log it prints the labelled events, a per-condition table of how often
each category fired (events per minute), and for drill runs a scorecard of
whether each deliberately triggered category was caught. It writes
<log>_detected.csv next to the log, and with --plot an event timeline PNG.
"""

import argparse
import csv
import glob
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import detectors  # noqa: E402
from detectors import CATEGORIES, f  # noqa: E402


def load(path):
    with open(path, newline="") as fh:
        lines = [ln for ln in fh if not ln.startswith("#")]
    rows = list(csv.DictReader(lines))
    for r in rows:  # older logs (or non-Windows ones) lack the derived columns
        if not any(r.get(k) not in (None, "") for k in detectors.DERIVED_COLS):
            r.update(detectors.derive(r))
    return rows


def expand(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            out += sorted(glob.glob(os.path.join(p, "*.csv")))
        else:
            out += sorted(glob.glob(p)) or [p]
    return [p for p in out if not p.endswith(("_events.csv", "_detected.csv"))]


def run_detector(rows):
    det = detectors.Detector()
    for r in rows:
        started, closed = det.update(r)
        for ev in started:
            ev["block"], ev["condition"] = r.get("block", ""), r.get("condition", "")
    return detectors.attribute(det.finish())


def condition_spans(rows):
    """[(condition, block, t0, t1)] in order."""
    spans = []
    for r in rows:
        t = f(r.get("elapsed_s"))
        key = (r.get("condition", ""), r.get("block", ""))
        if spans and (spans[-1][0], spans[-1][1]) == key:
            spans[-1][3] = t
        else:
            spans.append([key[0], key[1], t, t])
    return spans


def summarize(path, rows, events, show_events):
    name = os.path.basename(path)
    print(f"\n##### {name}  ({len(rows)} rows, {len(events)} events)")
    if show_events:
        for e in events:
            tag = e["category"]
            if tag == "jitter":
                tag = f"jitter<-{e['explained_by']}" if e["explained_by"] else "JITTER (unexplained)"
            print(f"  {e['t_start']:8.1f}-{e['t_end']:7.1f}s  [{e.get('condition', '')[:9]:9s}] "
                  f"{tag:22s} {e['detail']}")

    spans = condition_spans(rows)
    conds = []
    for c, *_ in spans:
        if c not in conds:
            conds.append(c)
    dur = {c: sum(max(0.0, (s[3] or 0) - (s[2] or 0)) for s in spans if s[0] == c) for c in conds}

    def cat_key(e):
        if e["category"] == "jitter":
            return "jitter*" if not e["explained_by"] else None
        return e["category"]

    cats = [c for c in CATEGORIES if c != "jitter"] + ["jitter*"]
    print("\nEvents per minute by condition (jitter* = jitter nothing else explains):")
    print(f"  {'condition':12s} {'min':>5s} " + " ".join(f"{c[:8]:>8s}" for c in cats))
    table = {}
    for c in conds:
        counts = {k: 0 for k in cats}
        for e in events:
            if e.get("condition") == c and cat_key(e):
                counts[cat_key(e)] += 1
        mins = dur[c] / 60 if dur[c] else 0
        table[c] = {k: (counts[k] / mins if mins else 0) for k in cats}
        print(f"  {c[:12]:12s} {mins:5.1f} " + " ".join(f"{table[c][k]:8.2f}" for k in cats))

    drill_cats = [c for c in conds if c in CATEGORIES]
    if drill_cats:
        print("\nDrill scorecard (did the category you triggered fire during its own block?):")
        quiet = table.get("quiet", {})
        for c in drill_cats:
            fired = [e for e in events if e.get("condition") == c and e["category"] == c]
            rate, base = table[c].get(c, 0), quiet.get(c, 0)
            verdict = "CAUGHT" if fired and rate > 2 * base + 0.1 else ("weak (also fires when quiet)" if fired else "missed")
            print(f"  {c:10s} {len(fired):3d} event(s), {rate:5.2f}/min vs quiet {base:5.2f}/min   {verdict}")
        if "object" in conds:
            unexplained = table["object"].get("jitter*", 0)
            print(f"\n  object block: {unexplained:.2f} unexplained-jitter events/min vs quiet "
                  f"{quiet.get('jitter*', 0):.2f}/min. Categories that fired during 'object': "
                  + (", ".join(k for k in cats if table['object'][k] > 0) or "none"))
    return table


def write_events(path, events):
    out = path[:-4] + "_detected.csv"
    fields = ["t_start", "t_end", "category", "explained_by", "detail", "strength", "block", "condition"]
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(events)
    return out


def plot(path, rows, events, outdir):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("--plot needs matplotlib:  pip install matplotlib")
        return
    t = [f(r.get("elapsed_s")) for r in rows]
    series = [("ns_per_iter_p99", "p99 ns/iter"), ("gap_total_ns", "interrupted ns"),
              ("temp_c_max", "temp C"), ("other_cpu_pct", "other CPU %"),
              ("wifi_bytes_sec", "Wi-Fi B/s"), ("wifi_signal_pct", "Wi-Fi signal %")]
    series = [(k, lab) for k, lab in series if any(f(r.get(k)) is not None for r in rows)]
    n = len(series) + 1
    fig, axes = plt.subplots(n, 1, figsize=(12, 1.6 * n + 1.6), sharex=True,
                             gridspec_kw={"height_ratios": [1] * len(series) + [2.2]})
    axes = list(axes) if n > 1 else [axes]
    spans = condition_spans(rows)
    shade = ["#00000000", "#0000000d"]
    for ax, (k, lab) in zip(axes, series):
        pts = [(ti, f(r.get(k))) for ti, r in zip(t, rows) if ti is not None and f(r.get(k)) is not None]
        if pts:
            xs, ys = zip(*pts)
            ax.plot(xs, ys, lw=0.7, color="#4C72B0")
        ax.set_ylabel(lab, fontsize=8)
        ax.tick_params(labelsize=7)
        ax.grid(alpha=0.2)
    palette = {"heat": "#C44E52", "usb": "#8172B3", "bluetooth": "#4C72B0", "power": "#CCB974",
               "software": "#DD8452", "wifi": "#55A868", "network": "#64B5CD", "you": "#937860",
               "hw_error": "#000000", "jitter": "#999999", "jitter*": "#E5197A"}
    ev_ax = axes[-1]
    rows_y = [c for c in CATEGORIES if c != "jitter"] + ["jitter", "jitter*"]
    for e in events:
        key = e["category"]
        if key == "jitter" and not e["explained_by"]:
            key = "jitter*"
        y = rows_y.index(key)
        ev_ax.broken_barh([(e["t_start"], max(e["t_end"] - e["t_start"], 0.5))], (y - 0.35, 0.7),
                          color=palette[key])
    ev_ax.set_yticks(range(len(rows_y)))
    ev_ax.set_yticklabels(["jitter (explained)" if c == "jitter" else
                           "JITTER (unexplained)" if c == "jitter*" else c for c in rows_y], fontsize=7)
    ev_ax.set_ylim(-0.6, len(rows_y) - 0.4)
    ev_ax.invert_yaxis()
    ev_ax.set_xlabel("seconds")
    for i, (c, b, t0, t1) in enumerate(spans):
        if t0 is None or t1 is None:
            continue
        for ax in axes:
            ax.axvspan(t0, t1, color=shade[i % 2], lw=0)
        if len(spans) > 1:
            axes[0].text((t0 + t1) / 2, 1.02, c, transform=axes[0].get_xaxis_transform(),
                         ha="center", fontsize=7)
    fig.tight_layout()
    os.makedirs(outdir, exist_ok=True)
    out = os.path.join(outdir, os.path.basename(path)[:-4] + "_events.png")
    fig.savefig(out, dpi=130)
    plt.close(fig)
    print(f"Plot: {out}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Label disturbances in cpu_radar logs")
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--quiet", action="store_true", help="don't list individual events")
    ap.add_argument("--plot", action="store_true")
    ap.add_argument("--plot-dir", default="plots")
    args = ap.parse_args(argv)
    files = expand(args.paths)
    if not files:
        print("No logs found.")
        return 1
    for p in files:
        rows = load(p)
        if not rows:
            continue
        events = run_detector(rows)
        summarize(p, rows, events, not args.quiet)
        print(f"Events written to {write_events(p, events)}")
        if args.plot:
            plot(p, rows, events, args.plot_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
