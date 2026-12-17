#!/usr/bin/env python3
"""
cpu_radar.py - log CPU timing jitter plus Windows power, thermal, device,
network and input signals to CSV, and label what disturbed the machine.

Standard library only. psutil is used if installed (names the busy processes,
adds CPU frequency and battery readings) but is not required.

Usage (from a terminal):
    python cpu_radar.py monitor                      # live: print labelled events until Ctrl+C
    python cpu_radar.py record --label baseline --duration 120
    python cpu_radar.py session --label phone        # alternate baseline / object blocks
    python cpu_radar.py drill                        # trigger each category on purpose, score detection
    python cpu_radar.py analyze runs/                # statistics (analyze.py)
    python cpu_radar.py detect runs/                 # event timeline (detect.py)

See README.md for the protocol.
"""

import argparse
import csv
import datetime as _dt
import os
import platform
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import detectors  # noqa: E402
import probes     # noqa: E402

psutil = probes.psutil

# ----------------------------------------------------------------------------
# Jitter probes
# ----------------------------------------------------------------------------

def _work_chunk(n):
    # Fixed, deterministic integer work; timing it shows how fast the core ran it.
    x = 0
    for i in range(n):
        x = (x * 1103515245 + i) & 0xFFFFFFFF
    return x


def calibrate_chunk(target_us=200):
    n = 1000
    while True:
        t0 = time.perf_counter_ns()
        _work_chunk(n)
        dt = time.perf_counter_ns() - t0
        if dt >= target_us * 1000 or n > 50_000_000:
            return n
        n *= 2


def _pct(sorted_vals, p):
    if not sorted_vals:
        return float("nan")
    k = (len(sorted_vals) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def sample_window(window_s, chunk_n, gap_threshold_ns):
    """
    Spend `window_s` alternating two probes:
      1. timed work chunks  -> how long fixed work takes (frequency / throttling / contention)
      2. tight counter spin -> gaps where the thread was interrupted or preempted
    """
    chunk_times = []
    gaps = []
    spin_reads = 0
    end = time.perf_counter_ns() + int(window_s * 1e9)
    pc = time.perf_counter_ns
    while True:
        now = pc()
        if now >= end:
            break
        # probe 1
        t0 = pc()
        _work_chunk(chunk_n)
        chunk_times.append(pc() - t0)
        # probe 2: ~2 ms of spinning on the high-resolution counter
        spin_end = pc() + 2_000_000
        prev = pc()
        while prev < spin_end:
            cur = pc()
            d = cur - prev
            if d > gap_threshold_ns:
                gaps.append(d)
            prev = cur
            spin_reads += 1

    s = sorted(chunk_times)
    mean = statistics.fmean(s) if s else float("nan")
    std = statistics.pstdev(s) if len(s) > 1 else 0.0
    return {
        "chunk_n": chunk_n,
        # per-iteration times are comparable across runs even if chunk_n differs
        "ns_per_iter_mean": round(mean / chunk_n, 4) if s else "",
        "ns_per_iter_min": round(s[0] / chunk_n, 4) if s else "",
        "ns_per_iter_p99": round(_pct(s, 0.99) / chunk_n, 4) if s else "",
        "chunk_count": len(s),
        "chunk_mean_ns": round(mean, 1),
        "chunk_std_ns": round(std, 1),
        "chunk_cv": round(std / mean, 6) if mean else "",
        "chunk_min_ns": s[0] if s else "",
        "chunk_p50_ns": round(_pct(s, 0.50), 1),
        "chunk_p99_ns": round(_pct(s, 0.99), 1),
        "chunk_max_ns": s[-1] if s else "",
        "spin_reads": spin_reads,
        "gap_count": len(gaps),
        "gap_total_ns": sum(gaps),
        "gap_max_ns": max(gaps) if gaps else 0,
    }


def psutil_snapshot():
    if psutil is None:
        return {}
    out = {}
    try:
        out["ps_cpu_percent"] = psutil.cpu_percent(interval=None)
    except Exception:
        pass
    try:
        f = psutil.cpu_freq()
        if f:
            out["ps_cpu_freq_mhz"] = round(f.current, 1)
    except Exception:
        pass
    try:
        b = psutil.sensors_battery()
        if b:
            out["ps_battery_pct"] = b.percent
            out["ps_plugged"] = int(bool(b.power_plugged))
    except Exception:
        pass
    try:  # Linux/macOS only; Windows returns nothing here
        temps = psutil.sensors_temperatures() if hasattr(psutil, "sensors_temperatures") else {}
        for name, entries in (temps or {}).items():
            if entries:
                out[f"ps_temp_{name}"] = entries[0].current
    except Exception:
        pass
    return out


def set_high_priority():
    if psutil is not None:
        try:
            p = psutil.Process()
            if platform.system() == "Windows":
                p.nice(psutil.HIGH_PRIORITY_CLASS)
            return
        except Exception:
            pass
    if platform.system() == "Windows":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00000080)  # HIGH_PRIORITY_CLASS
        except Exception:
            pass


def pin_to_core(core):
    if core is None:
        return
    if psutil is not None:
        try:
            psutil.Process().cpu_affinity([core])
            return
        except Exception:
            pass
    if platform.system() == "Windows":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            k32.SetProcessAffinityMask(k32.GetCurrentProcess(), 1 << core)
        except Exception:
            pass
    elif hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, {core})



# ----------------------------------------------------------------------------
# Recording
# ----------------------------------------------------------------------------

BASE_COLS = ["timestamp", "elapsed_s", "label", "block", "condition"]
JITTER_COLS = ["chunk_n", "ns_per_iter_mean", "ns_per_iter_min", "ns_per_iter_p99", "chunk_count",
               "chunk_mean_ns", "chunk_std_ns", "chunk_cv", "chunk_min_ns", "chunk_p50_ns",
               "chunk_p99_ns", "chunk_max_ns", "spin_reads", "gap_count", "gap_total_ns", "gap_max_ns"]
EVENT_FIELDS = ["t_start", "t_end", "category", "detail", "strength", "block", "condition"]

# Things to do in `drill` mode. Each step is (condition, seconds, instruction).
DRILL_STEPS = [
    ("quiet", 45, "Hands off. Nothing plugged in or out. This is the reference."),
    ("you", 30, "Move the mouse / type / touch the trackpad now and then for the whole block."),
    ("usb", 30, "Plug a USB stick or mouse in, wait 10 s, unplug it, repeat."),
    ("software", 30, "Start something heavy now, e.g. open a few browser tabs or a video, then close it."),
    ("wifi", 30, "Start a big download or stream on Wi-Fi (or walk the laptop/phone hotspot around)."),
    ("bluetooth", 30, "Connect or disconnect Bluetooth earbuds / a phone, or play audio to BT headphones."),
    ("power", 30, "Unplug the charger for ~10 s, then plug it back in (laptop), or switch power plan."),
    ("heat", 90, "Cover the air intake / vents loosely with a cloth or a book (don't seal it) for this block."),
    ("quiet", 45, "Remove everything. Hands off again."),
    ("object", 60, "Place your test object (metal, a powered-on phone, etc.) next to the machine. Hands off."),
    ("quiet", 45, "Remove the object. Hands off."),
]


class Recorder:
    def __init__(self, args, live_events=True):
        self.args = args
        self.live_events = live_events
        os.makedirs(args.outdir, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = os.path.join(args.outdir, f"{stamp}_{args.label}.csv")
        self.ev_path = self.path[:-4] + "_events.csv"
        self.tp = probes.TypeperfReader()
        self.sp = probes.SystemProbe()
        self.slow = probes.SlowProbe()
        self.det = detectors.Detector()
        self.writer = self.fh = None
        self.ev_fh = open(self.ev_path, "w", newline="")
        self.ev_writer = csv.DictWriter(self.ev_fh, fieldnames=EVENT_FIELDS, extrasaction="ignore")
        self.ev_writer.writeheader()
        self.t_start = None
        self.cur_block, self.cur_cond = 0, args.label

    def start(self):
        pin_to_core(self.args.core)
        set_high_priority()
        if probes.IS_WINDOWS:
            print("Starting Windows probes (checking which counters exist, ~10-20 s)...")
        else:
            print("Not Windows: logging timing jitter only.")
        for p in (self.tp, self.sp, self.slow):
            p.start()
        print("Calibrating work chunk...", end=" ", flush=True)
        self.chunk_n = self.args.chunk_n or calibrate_chunk(self.args.chunk_us)
        print(f"{self.chunk_n} iterations per chunk "
              f"(pass --chunk-n {self.chunk_n} to other runs to keep them identical).")
        if psutil:
            psutil.cpu_percent(interval=None)
        self.tp.ready.wait(timeout=60)  # need the counter names before fixing the CSV columns
        time.sleep(1.5 if probes.IS_WINDOWS else 0)
        self.t_start = time.perf_counter()

    def _open(self, extra_keys):
        fixed = set(BASE_COLS + JITTER_COLS + probes.SYSTEM_COLS + probes.SLOW_COLS + detectors.DERIVED_COLS)
        self.columns = (BASE_COLS + JITTER_COLS + detectors.DERIVED_COLS + probes.SYSTEM_COLS +
                        probes.SLOW_COLS + sorted(k for k in extra_keys if k not in fixed))
        self.fh = open(self.path, "w", newline="")
        self.fh.write(f"# cpu_radar v2 host={platform.node()} os={platform.platform()} "
                      f"python={platform.python_version()} chunk_n={self.chunk_n} "
                      f"window_s={self.args.window} core={self.args.core}\n")
        self.writer = csv.DictWriter(self.fh, fieldnames=self.columns, extrasaction="ignore")
        self.writer.writeheader()

    def _emit(self, started, closed):
        for ev in closed:
            self.ev_writer.writerow(ev)
        if closed:
            self.ev_fh.flush()
        if self.live_events:
            for ev in started:
                print(f"\r{ev['t_start']:8.1f}s  {ev['category'].upper():10s} {ev['detail']}" + " " * 10)

    def log_for(self, seconds, block, condition):
        self.cur_block, self.cur_cond = block, condition
        end = time.perf_counter() + seconds
        n = 0
        while seconds <= 0 or time.perf_counter() < end:
            j = sample_window(self.args.window, self.chunk_n, self.args.gap_us * 1000)
            extra = {}
            extra.update(self.tp.snapshot())
            extra.update(self.sp.snapshot())
            extra.update(self.slow.snapshot())
            extra.update(psutil_snapshot())
            extra.update(detectors.derive(extra))
            if self.writer is None:
                self._open(set(self.tp.columns) | set(extra.keys()))
            row = {
                "timestamp": _dt.datetime.now().isoformat(timespec="milliseconds"),
                "elapsed_s": round(time.perf_counter() - self.t_start, 3),
                "label": self.args.label, "block": block, "condition": condition,
                **j, **extra,
            }
            self.writer.writerow(row)
            started, closed = self.det.update(row)
            for ev in started + closed:
                ev.setdefault("block", block)
                ev.setdefault("condition", condition)
            self._emit(started, closed)
            n += 1
            if n % max(1, int(1 / self.args.window)) == 0:
                self.fh.flush()
                left = f"{max(0, end - time.perf_counter()):5.0f}s left" if seconds > 0 else "Ctrl+C to stop"
                print(f"\r  [{condition[:9]:9s}] {j['ns_per_iter_mean']:7.2f} ns/iter  cv={j['chunk_cv']:.3f}  "
                      f"gaps={j['gap_count']:4d}  {left} ", end="", flush=True)
        print()

    def close(self):
        for p in (self.tp, self.sp, self.slow):
            p.stop()
        for ev in self.det.finish():
            self.ev_writer.writerow(ev)
        self.ev_fh.close()
        if self.fh:
            self.fh.close()
        print(f"Saved {self.path}\n      {self.ev_path}")
        print(f"Next: python detect.py \"{self.path}\" --plot")


def cmd_record(args):
    rec = Recorder(args)
    rec.start()
    if args.settle:
        print(f"Settling {args.settle}s (not logged)...")
        time.sleep(args.settle)
    try:
        rec.log_for(args.duration, block=0, condition=args.label)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        rec.close()


def cmd_monitor(args):
    args.duration = 0  # run until Ctrl+C
    print("Live event monitor. Events print as they start. Ctrl+C to stop.")
    cmd_record(args)


def _run_steps(args, steps):
    rec = Recorder(args)
    rec.start()
    try:
        for b, (cond, secs, instruction) in enumerate(steps):
            print(f"\nBlock {b + 1}/{len(steps)} [{cond}] ({secs:.0f} s): {instruction}")
            if not args.no_prompt:
                input("Press Enter to start this block...")
            if args.settle:
                time.sleep(args.settle)
            rec.log_for(secs, block=b, condition=cond)
    except KeyboardInterrupt:
        print("\nStopped early.")
    finally:
        rec.close()


def cmd_session(args):
    """Alternate baseline / test blocks (ABAB...) in one file."""
    steps = []
    for b in range(args.blocks):
        if b % 2 == 0:
            steps.append(("baseline", args.block_seconds, "REMOVE the object. Keep hands away."))
        else:
            steps.append(("test", args.block_seconds, f"PLACE the object ({args.label}). Keep hands away."))
    _run_steps(args, steps)


def cmd_drill(args):
    """Trigger each category on purpose so you can see whether the detectors catch it."""
    steps = DRILL_STEPS
    if args.only:
        keep = set(args.only.split(","))
        steps = [s for s in steps if s[0] in keep or s[0] == "quiet"]
    steps = [(c, s * args.time_scale, i) for c, s, i in steps]
    print("Drill: you'll be asked to cause each kind of disturbance in turn.")
    print("Skip a step you can't do by just pressing Enter and leaving the machine alone.")
    _run_steps(args, steps)


def main():
    ap = argparse.ArgumentParser(description="CPU timing-jitter + system-signal logger and event labeller")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, label_required=True, default_label=None):
        p.add_argument("--label", required=label_required, default=default_label,
                       help="name for this run, e.g. baseline, metal, phone")
        p.add_argument("--outdir", default="runs")
        p.add_argument("--window", type=float, default=0.25, help="seconds per CSV row (default 0.25)")
        p.add_argument("--chunk-us", type=int, default=200, help="target length of a work chunk in us")
        p.add_argument("--chunk-n", type=int, default=None,
                       help="fixed iterations per chunk (skips calibration; use the same value across runs)")
        p.add_argument("--gap-us", type=int, default=5, help="spin gaps above this count as interruptions")
        p.add_argument("--core", type=int, default=None, help="pin to one logical core (e.g. 2)")
        p.add_argument("--settle", type=float, default=5, help="seconds to wait before logging")
        p.add_argument("--no-prompt", action="store_true", help="don't wait for Enter between blocks")

    p = sub.add_parser("monitor", help="log and print labelled events live until Ctrl+C")
    common(p, False, "monitor")
    p.set_defaults(func=cmd_monitor, settle=0)

    p = sub.add_parser("record", help="log one condition for a fixed time")
    common(p)
    p.add_argument("--duration", type=float, default=120)
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("session", help="alternate baseline/test blocks in one run")
    common(p)
    p.add_argument("--blocks", type=int, default=12,
                   help="number of blocks, alternating baseline/test (default 12 = 6 each)")
    p.add_argument("--block-seconds", type=float, default=30)
    p.set_defaults(func=cmd_session)

    p = sub.add_parser("drill", help="guided run that triggers each category on purpose")
    common(p, False, "drill")
    p.add_argument("--only", help="comma list of steps to keep, e.g. usb,heat (quiet blocks always kept)")
    p.add_argument("--time-scale", type=float, default=1.0, help="multiply every block length")
    p.set_defaults(func=cmd_drill)

    for name in ("analyze", "detect"):
        p = sub.add_parser(name, help=f"run {name}.py (pass its options after the paths)")
        p.add_argument("rest", nargs=argparse.REMAINDER)

    args = ap.parse_args()
    if args.cmd in ("analyze", "detect"):
        mod = __import__(args.cmd)
        return mod.main(args.rest)
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
