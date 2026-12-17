"""
detectors.py - turn the logged signals into labelled events.

Categories (in the order they are checked):

  heat        temperature rising, thermal throttling (% Passive Limit < 100),
              or clock performance dropping while temperature rises
  usb         a USB / storage / HID device was added or removed
  bluetooth   a Bluetooth device appeared or disappeared, or Bluetooth traffic spiked
  power       charger plugged/unplugged, power plan changed, power meter jumped
  software    other processes using much more CPU, the run queue filling,
              or a disk burst (names the busiest processes if psutil is installed)
  wifi        Wi-Fi traffic burst, signal strength or link rate change, roaming
  network     traffic burst on another adapter (Ethernet etc.)
  you         keyboard / mouse / touch input (a confound for every experiment)
  hw_error    a WHEA corrected hardware error was logged (rare; EMI is one possible cause)
  jitter      the timing probes moved and nothing above explains it.
              This is where EMI or anything "radar-like" would have to show up,
              but it is also where unknown software noise ends up.

A Detector consumes rows one at a time (live, or replayed from a CSV) and
returns events. Each event has: t_start, t_end, category, detail, strength.
"""

import math
import statistics
from collections import deque

CATEGORIES = ["heat", "usb", "bluetooth", "power", "software", "wifi", "network",
              "you", "hw_error", "jitter"]

DERIVED_COLS = ["temp_c_max", "passive_limit_min", "cpu_perf_pct", "cpu_freq_mhz",
                "interrupts_sec", "ctx_switch_sec", "run_queue", "disk_bytes_sec",
                "power_meter_mw", "wifi_bytes_sec", "bt_bytes_sec", "other_net_bytes_sec",
                "net_rx_errors"]

WIFI_WORDS = ("wi_fi", "wifi", "wireless", "wlan", "802_11")
BT_WORDS = ("bluetooth",)
SKIP_ADAPTER_WORDS = ("loopback", "isatap", "teredo", "6to4", "pseudo", "vethernet", "hyper_v",
                      "wan_miniport", "virtual", "vmware", "virtualbox", "wsl")


def f(v):
    if v is None or v == "":
        return None
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def derive(row):
    """Collapse the many per-instance counter columns into a few named signals."""
    d = {}
    temps, passive, power = [], [], []
    wifi = bt = other = 0.0
    have_net = False
    errs = 0.0
    for k, v in row.items():
        if not k.startswith("pc_"):
            continue
        x = f(v)
        if x is None:
            continue
        kl = k.lower()
        if kl.startswith("pc_thermal_zone") and kl.endswith("_temperature"):
            if x > 200:  # kelvin; 0 or tiny values mean "not reported"
                temps.append(x - 273.15)
        elif kl.startswith("pc_thermal_zone") and kl.endswith("_passive_limit"):
            passive.append(x)
        elif (kl.startswith("pc_power_meter") or kl.startswith("pc_energy_meter")) and kl.endswith("_power"):
            power.append(x)
        elif kl.startswith("pc_network_interface") and kl.endswith("_bytes_total_sec"):
            if any(w in kl for w in SKIP_ADAPTER_WORDS):
                continue
            have_net = True
            if any(w in kl for w in WIFI_WORDS):
                wifi += x
            elif any(w in kl for w in BT_WORDS):
                bt += x
            else:
                other += x
        elif kl.startswith("pc_network_interface") and kl.endswith("_packets_received_errors"):
            errs += x
    d["temp_c_max"] = round(max(temps), 2) if temps else ""
    d["passive_limit_min"] = min(passive) if passive else ""
    d["power_meter_mw"] = sum(power) if power else ""
    d["wifi_bytes_sec"] = round(wifi, 1) if have_net else ""
    d["bt_bytes_sec"] = round(bt, 1) if have_net else ""
    d["other_net_bytes_sec"] = round(other, 1) if have_net else ""
    d["net_rx_errors"] = errs if have_net else ""
    d["cpu_perf_pct"] = row.get("pc_Processor_Information_Processor_Performance", "")
    d["cpu_freq_mhz"] = row.get("pc_Processor_Information_Processor_Frequency", "") or row.get("ps_cpu_freq_mhz", "")
    d["interrupts_sec"] = row.get("pc_Processor_Information_Interrupts_sec", "")
    d["ctx_switch_sec"] = row.get("pc_System_Context_Switches_sec", "")
    d["run_queue"] = row.get("pc_System_Processor_Queue_Length", "")
    d["disk_bytes_sec"] = row.get("pc_PhysicalDisk_Disk_Bytes_sec", "")
    return d


class Rolling:
    """Median and robust spread of a signal over the last `span` seconds, ignoring the newest `gap` seconds."""

    def __init__(self, span=60.0, gap=3.0, min_n=12):
        self.span, self.gap, self.min_n = span, gap, min_n
        self.buf = deque()

    def add(self, t, x):
        if x is not None:
            self.buf.append((t, x))
        while self.buf and self.buf[0][0] < t - self.span - self.gap:
            self.buf.popleft()

    def stats(self, t):
        vals = [x for (ts, x) in self.buf if ts <= t - self.gap]
        if len(vals) < self.min_n:
            return None, None
        med = statistics.median(vals)
        mad = statistics.median(abs(v - med) for v in vals) * 1.4826
        return med, mad

    def z(self, t, x, floor):
        """Robust z-score; `floor` stops tiny spreads from turning noise into huge z values."""
        med, mad = self.stats(t)
        if med is None or x is None:
            return None, med
        return (x - med) / max(mad, floor, 1e-12), med


class Detector:
    def __init__(self, hold_s=2.0):
        self.hold_s = hold_s             # an event stays open this long after its trigger stops
        self.r = {k: Rolling() for k in (
            "temp", "perf", "other_cpu", "disk", "power", "wifi", "bt", "net", "wsig",
            "irq", "p99", "gap", "nsmin")}
        self.r["temp"] = Rolling(span=90, gap=10, min_n=20)  # thermal changes are slow
        self.open = {}                   # category -> event dict
        self.prev = {}
        self.events = []

    # --- helpers ---------------------------------------------------------------
    def _trigger(self, t, cat, detail, strength):
        ev = self.open.get(cat)
        if ev is None:
            ev = {"t_start": t, "t_end": t, "category": cat, "detail": detail,
                  "strength": round(strength, 2), "_last": t, "_new": True}
            self.open[cat] = ev
        else:
            ev["_last"] = t
            ev["t_end"] = t
            if strength > ev["strength"]:
                ev["strength"] = round(strength, 2)
                if detail:
                    ev["detail"] = detail

    def _close_stale(self, t):
        closed = []
        for cat, ev in list(self.open.items()):
            if t - ev["_last"] > self.hold_s:
                ev["t_end"] = ev["_last"]
                closed.append(ev)
                del self.open[cat]
        return closed

    # --- main ------------------------------------------------------------------
    def update(self, row):
        """Feed one row. Returns (newly_started_events, closed_events)."""
        t = f(row.get("elapsed_s"))
        if t is None:
            return [], []
        d = {k: row.get(k, "") for k in DERIVED_COLS}
        if all(d[k] in ("", None) for k in DERIVED_COLS):
            d = derive(row)
        g = lambda k: f(d.get(k) if k in d else row.get(k))
        prev = self.prev

        # heat ------------------------------------------------------------------
        temp, perf, passive = g("temp_c_max"), g("cpu_perf_pct"), g("passive_limit_min")
        zt, tmed = self.r["temp"].z(t, temp, floor=0.5)
        zp, pmed = self.r["perf"].z(t, perf, floor=1.0)
        if passive is not None and passive < 100:
            self._trigger(t, "heat", f"thermal throttling, passive limit {passive:.0f}%", 100 - passive)
        if temp is not None and tmed is not None and temp - tmed >= 2.0:
            self._trigger(t, "heat", f"temperature +{temp - tmed:.1f} C to {temp:.1f} C", temp - tmed)
        if (perf is not None and pmed and (pmed - perf) / pmed > 0.08 and
                temp is not None and tmed is not None and temp - tmed >= 1.0):
            self._trigger(t, "heat", f"clock perf -{(pmed - perf) / pmed * 100:.0f}% while temp rose",
                          (pmed - perf) / pmed * 10)

        # devices ---------------------------------------------------------------
        for key, sign in (("dev_added", "+"), ("dev_removed", "-")):
            ids = [x for x in str(row.get(key) or "").split(";") if x]
            usb = [x for x in ids if x.upper().startswith(("USB\\", "USBSTOR\\", "HID\\", "USB4\\", "SCSI\\", "STORAGE\\"))]
            bt = [x for x in ids if x.upper().startswith(("BTHENUM\\", "BTHLE\\", "BTHLEDEVICE\\", "BTH\\"))]
            if usb:
                self._trigger(t, "usb", f"{sign}{len(usb)} device(s): {usb[0][:60]}", len(usb))
            if bt:
                self._trigger(t, "bluetooth", f"{sign}{len(bt)} BT device(s): {bt[0][:60]}", len(bt))
            if ids and not usb and not bt:
                self._trigger(t, "usb", f"{sign}{len(ids)} other device(s): {ids[0][:60]}", len(ids) * 0.5)
        for key, cat in (("dev_usb", "usb"), ("dev_bt", "bluetooth")):
            cur, old = g(key), prev.get(key)
            if cur is not None and old is not None and cur != old and not row.get("dev_added") and not row.get("dev_removed"):
                self._trigger(t, cat, f"{key} {old:.0f} -> {cur:.0f}", abs(cur - old))

        # power -----------------------------------------------------------------
        for key, label in (("ac_online", "charger"), ("battery_charging", "charging")):
            cur, old = g(key), prev.get(key)
            if cur is not None and old is not None and cur != old:
                self._trigger(t, "power", f"{label} {'connected' if cur else 'disconnected'}", 10)
        scheme, old_scheme = row.get("power_scheme") or "", prev.get("power_scheme") or ""
        if scheme and old_scheme and scheme != old_scheme:
            self._trigger(t, "power", f"power plan -> {scheme}", 10)
        pw = g("power_meter_mw")
        zw, wmed = self.r["power"].z(t, pw, floor=max(200.0, 0.05 * abs(pw or 0)))
        if zw is not None and abs(zw) > 5 and wmed and abs(pw - wmed) / max(wmed, 1) > 0.15:
            self._trigger(t, "power", f"power meter {wmed / 1000:.1f} W -> {pw / 1000:.1f} W", abs(zw))

        # software --------------------------------------------------------------
        oc = g("other_cpu_pct")
        zo, omed = self.r["other_cpu"].z(t, oc, floor=2.0)
        top = row.get("top_procs") or ""
        if oc is not None and omed is not None and oc - omed > 12 and oc > 15:
            self._trigger(t, "software", f"other processes {omed:.0f}% -> {oc:.0f}% CPU {top}".strip(), (oc - omed) / 10)
        rq = g("run_queue")
        if rq is not None and rq >= 8:
            self._trigger(t, "software", f"run queue {rq:.0f} {top}".strip(), rq / 4)
        disk = g("disk_bytes_sec")
        zd, dmed = self.r["disk"].z(t, disk, floor=1e6)
        if zd is not None and zd > 6 and disk > 5e6:
            self._trigger(t, "software", f"disk burst {disk / 1e6:.1f} MB/s {top}".strip(), zd / 3)

        # wifi / bluetooth / network traffic ------------------------------------
        for key, rk, cat, floor_b in (("wifi_bytes_sec", "wifi", "wifi", 20e3),
                                      ("bt_bytes_sec", "bt", "bluetooth", 5e3),
                                      ("other_net_bytes_sec", "net", "network", 20e3)):
            x = g(key)
            zx, xmed = self.r[rk].z(t, x, floor=floor_b)
            if zx is not None and zx > 6 and x - (xmed or 0) > 3 * floor_b:
                self._trigger(t, cat, f"traffic {x / 1e3:.0f} KB/s (usual {xmed / 1e3:.0f})", zx / 3)
            self.r[rk].add(t, x)
        sig = g("wifi_signal_pct")
        zs, smed = self.r["wsig"].z(t, sig, floor=2.0)
        if sig is not None and smed is not None and abs(sig - smed) >= 8:
            self._trigger(t, "wifi", f"signal {smed:.0f}% -> {sig:.0f}%", abs(sig - smed) / 4)
        for key, label in (("wifi_bssid", "roamed to another access point"), ("wifi_channel", "channel changed"),
                           ("wifi_rx_mbps", "link rate changed"), ("wifi_state", "connection state changed")):
            cur, old = row.get(key) or "", prev.get(key) or ""
            if cur and old and cur != old:
                self._trigger(t, "wifi", f"{label}: {old} -> {cur}", 3)

        # you -------------------------------------------------------------------
        idle = g("idle_input_ms")
        if idle is not None and idle < 1500:
            self._trigger(t, "you", "keyboard/mouse/touch input", 1)

        # hardware errors -------------------------------------------------------
        wh = g("whea_events_30s")
        if wh:
            self._trigger(t, "hw_error", f"{wh:.0f} WHEA hardware error event(s) in last 30 s", wh)

        # jitter (raw; attribute() decides later whether anything explains it) --
        p99, gap, nsmin = g("ns_per_iter_p99"), g("gap_total_ns"), g("ns_per_iter_min")
        zq, qmed = self.r["p99"].z(t, p99, floor=0.02 * (p99 or 1))
        zg, gmed = self.r["gap"].z(t, gap, floor=0.05 * (gap or 1))
        zn, nmed = self.r["nsmin"].z(t, nsmin, floor=0.01 * (nsmin or 1))
        irq = g("interrupts_sec")
        zi, imed = self.r["irq"].z(t, irq, floor=0.05 * (irq or 1))
        parts = []
        if zq is not None and zq > 6:
            parts.append(f"p99 loop time +{(p99 - qmed) / qmed * 100:.0f}%")
        if zg is not None and zg > 6:
            parts.append(f"interruptions +{(gap - gmed) / max(gmed, 1) * 100:.0f}%")
        if zn is not None and abs(zn) > 6:
            parts.append(f"best-case loop time {(nsmin - nmed) / nmed * 100:+.1f}%")
        if zi is not None and zi > 6:
            parts.append(f"interrupts/s +{(irq - imed) / max(imed, 1) * 100:.0f}%")
        if parts:
            self._trigger(t, "jitter", ", ".join(parts), max(z for z in (zq, zg, abs(zn or 0), zi) if z is not None) / 3)

        # update baselines (after testing, so a spike doesn't hide itself) ------
        for k, x in (("temp", temp), ("perf", perf), ("other_cpu", oc), ("disk", disk), ("power", pw),
                     ("wsig", sig), ("p99", p99), ("gap", gap), ("nsmin", nsmin), ("irq", irq)):
            self.r[k].add(t, x)
        for k in ("dev_usb", "dev_bt", "ac_online", "battery_charging"):
            if g(k) is not None:
                prev[k] = g(k)
        for k in ("power_scheme", "wifi_bssid", "wifi_channel", "wifi_rx_mbps", "wifi_state"):
            if row.get(k):
                prev[k] = row.get(k)

        started = []
        for ev in self.open.values():
            if ev.pop("_new", False):
                started.append(ev)
        closed = self._close_stale(t)
        self.events += closed
        return started, closed

    def finish(self):
        for ev in self.open.values():
            ev.pop("_new", None)
            self.events.append(ev)
        self.open = {}
        evs = sorted(self.events, key=lambda e: e["t_start"])
        for e in evs:
            e.pop("_last", None)
        return evs


def attribute(events, window_s=3.0):
    """
    Give each 'jitter' event an explanation if another event overlaps it (+-window_s).
    Unexplained jitter keeps category 'jitter' with explained_by='' - those are the
    interesting ones (possible EMI, or a cause this tool can't see).
    """
    others = [e for e in events if e["category"] != "jitter"]
    for e in events:
        if e["category"] != "jitter":
            e["explained_by"] = ""
            continue
        causes = sorted({o["category"] for o in others
                         if o["t_start"] - window_s <= e["t_end"] and o["t_end"] + window_s >= e["t_start"]})
        e["explained_by"] = "+".join(causes)
    return events
