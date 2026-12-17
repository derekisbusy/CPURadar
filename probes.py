"""
probes.py - background readers for the slower Windows signals.

Everything here uses the standard library (ctypes + tools that ship with
Windows). psutil is used only to name the busiest other processes.
Every probe fails quietly: if a signal isn't available, its columns stay empty.

Probe                 Source                                   Period
--------------------  ---------------------------------------  ------
TypeperfReader        typeperf (perf counters)                 1 s
SystemProbe           GetSystemPowerStatus, GetSystemTimes,    1 s
                      GetProcessTimes, GetLastInputInfo,
                      CM_Get_Device_ID_List (device list)      2 s
                      psutil top processes (optional)          2 s
SlowProbe             netsh wlan show interfaces               5 s
                      powercfg /getactivescheme                10 s
                      wevtutil (WHEA hardware-error events)    30 s
"""

import csv
import ctypes
import platform
import re
import shutil
import subprocess
import threading
import time

IS_WINDOWS = platform.system() == "Windows"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

try:
    import psutil
except ImportError:
    psutil = None


def _run(cmd, timeout=10):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             creationflags=NO_WINDOW, errors="replace")
        return out.returncode, out.stdout
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


# ----------------------------------------------------------------------------
# typeperf
# ----------------------------------------------------------------------------

TYPEPERF_COUNTERS = [
    # CPU clock / throttling / interrupts
    r"\Processor Information(_Total)\Processor Frequency",
    r"\Processor Information(_Total)\% Processor Performance",
    r"\Processor Information(_Total)\% Processor Utility",
    r"\Processor Information(_Total)\% Processor Time",
    r"\Processor Information(_Total)\Interrupts/sec",
    r"\Processor Information(_Total)\% Interrupt Time",
    r"\Processor Information(_Total)\% DPC Time",
    r"\System\Context Switches/sec",
    r"\System\Processor Queue Length",
    # heat
    r"\Thermal Zone Information(*)\Temperature",
    r"\Thermal Zone Information(*)\% Passive Limit",
    # power
    r"\Power Meter(*)\Power",
    r"\Energy Meter(*)\Power",
    # network (per adapter: Wi-Fi, Bluetooth PAN, Ethernet...)
    r"\Network Interface(*)\Bytes Total/sec",
    r"\Network Interface(*)\Packets/sec",
    r"\Network Interface(*)\Packets Received Errors",
    # disk (background software often shows up here first)
    r"\PhysicalDisk(_Total)\Disk Bytes/sec",
]


def short_counter_name(full):
    # "\\HOST\Processor Information(_Total)\Processor Frequency" -> "pc_Processor_Information_Processor_Frequency"
    # Instance names can contain backslashes, e.g. "Thermal Zone Information(\_TZ.TZ00)".
    full = full.strip('"')
    m = re.match(r"^\\\\[^\\]+\\(.+)\\([^\\]+)$", full)
    obj, name = (m.group(1), m.group(2)) if m else ("", full.rsplit("\\", 1)[-1])
    inst = ""
    if "(" in obj and obj.endswith(")"):
        inst = obj[obj.index("(") + 1:-1].lstrip("\\")
        obj = obj[: obj.index("(")]
    tag = f"{obj}_{inst}_{name}" if inst and inst != "_Total" else f"{obj}_{name}"
    clean = "".join(c if c.isalnum() else "_" for c in tag)
    while "__" in clean:
        clean = clean.replace("__", "_")
    return "pc_" + clean.strip("_")


class TypeperfReader(threading.Thread):
    """Runs `typeperf` in the background and keeps the latest values."""

    def __init__(self, interval_s=1):
        super().__init__(daemon=True)
        self.interval_s = max(1, int(interval_s))
        self.latest = {}
        self.columns = []
        self.ready = threading.Event()
        self._lock = threading.Lock()
        self._proc = None
        self.available = IS_WINDOWS and shutil.which("typeperf") is not None

    def run(self):
        if not self.available:
            self.ready.set()
            return
        # typeperf aborts on unknown counters, so keep only the ones this machine has.
        counters = [c for c in TYPEPERF_COUNTERS if self._counter_exists(c)]
        if not counters:
            self.available = False
            self.ready.set()
            return
        try:
            self._proc = subprocess.Popen(
                ["typeperf", *counters, "-si", str(self.interval_s)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                creationflags=NO_WINDOW, errors="replace")
        except OSError:
            self.available = False
            self.ready.set()
            return
        header = None
        for line in self._proc.stdout:
            line = line.strip()
            if not line.startswith('"'):
                continue
            row = next(csv.reader([line]))
            if header is None:
                header = [short_counter_name(h) for h in row[1:]]
                with self._lock:
                    self.columns = header
                continue
            vals = {}
            for name, v in zip(header, row[1:]):
                try:
                    vals[name] = float(v)
                except ValueError:
                    vals[name] = ""
            with self._lock:
                self.latest = vals
            self.ready.set()
        self.ready.set()

    @staticmethod
    def _counter_exists(counter):
        code, out = _run(["typeperf", counter, "-sc", "1"])
        return code == 0 and "Error" not in out

    def snapshot(self):
        with self._lock:
            return dict(self.latest)

    def stop(self):
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


# ----------------------------------------------------------------------------
# ctypes system probe
# ----------------------------------------------------------------------------

SYSTEM_COLS = [
    "ac_online", "battery_pct", "battery_charging",
    "other_cpu_pct", "self_cpu_pct", "idle_input_ms",
    "dev_total", "dev_usb", "dev_hid", "dev_bt", "dev_added", "dev_removed",
    "top_procs",
]
SLOW_COLS = ["wifi_state", "wifi_signal_pct", "wifi_rx_mbps", "wifi_tx_mbps", "wifi_channel",
             "wifi_bssid", "power_scheme", "whea_events_30s"]
EVENT_COLS = {"dev_added", "dev_removed"}  # reported once, then cleared

USB_PREFIXES = ("USB\\", "USBSTOR\\", "USB4\\")
HID_PREFIXES = ("HID\\",)
BT_PREFIXES = ("BTHENUM\\", "BTHLE\\", "BTHLEDEVICE\\", "BTH\\")


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_ulong)]


def _ft():
    return ctypes.c_ulonglong(0)  # FILETIME has the same layout as a little-endian uint64


class SystemProbe(threading.Thread):
    def __init__(self, period_s=1.0):
        super().__init__(daemon=True)
        self.period_s = period_s
        self.available = IS_WINDOWS
        self._lock = threading.Lock()
        self._vals = {}
        self._events = {"dev_added": [], "dev_removed": []}
        self._stop = threading.Event()
        self._prev_sys = None
        self._prev_proc = None
        self._devices = None
        self._tick = 0
        if self.available:
            self.k32 = ctypes.windll.kernel32
            self.u32 = ctypes.windll.user32
            # 64-bit handles: the pseudo-handle -1 must not be truncated to a 32-bit int
            self.k32.GetCurrentProcess.restype = ctypes.c_void_p
            self.k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
            self.k32.GetTickCount.restype = ctypes.c_ulong
            try:
                self.cfg = ctypes.windll.cfgmgr32
            except OSError:
                self.cfg = None

    # --- individual readers -------------------------------------------------
    def _power(self):
        s = _SYSTEM_POWER_STATUS()
        if not self.k32.GetSystemPowerStatus(ctypes.byref(s)):
            return {}
        out = {}
        if s.ACLineStatus in (0, 1):
            out["ac_online"] = int(s.ACLineStatus)
        if s.BatteryLifePercent <= 100:
            out["battery_pct"] = int(s.BatteryLifePercent)
        if s.BatteryFlag != 255 and not (s.BatteryFlag & 128):  # 128 = no battery
            out["battery_charging"] = int(bool(s.BatteryFlag & 8))
        return out

    def _cpu(self):
        idle, kern, user = _ft(), _ft(), _ft()
        if not self.k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return {}
        c, e, pk, pu = _ft(), _ft(), _ft(), _ft()
        self.k32.GetProcessTimes(self.k32.GetCurrentProcess(), ctypes.byref(c), ctypes.byref(e),
                                 ctypes.byref(pk), ctypes.byref(pu))
        sysv = (idle.value, kern.value, user.value)
        procv = pk.value + pu.value
        out = {}
        if self._prev_sys:
            d_idle = sysv[0] - self._prev_sys[0]
            d_total = (sysv[1] - self._prev_sys[1]) + (sysv[2] - self._prev_sys[2])  # kernel includes idle
            d_busy = d_total - d_idle
            d_proc = procv - self._prev_proc
            if d_total > 0:
                out["self_cpu_pct"] = round(100.0 * d_proc / d_total, 2)
                out["other_cpu_pct"] = round(max(0.0, 100.0 * (d_busy - d_proc) / d_total), 2)
        self._prev_sys, self._prev_proc = sysv, procv
        return out

    def _input(self):
        li = _LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(li)
        if not self.u32.GetLastInputInfo(ctypes.byref(li)):
            return {}
        now = self.k32.GetTickCount() & 0xFFFFFFFF
        return {"idle_input_ms": (now - li.dwTime) & 0xFFFFFFFF}

    def _device_ids(self):
        if not self.cfg:
            return None
        CM_GETIDLIST_FILTER_PRESENT = 0x00000100
        size = ctypes.c_ulong(0)
        if self.cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), None, CM_GETIDLIST_FILTER_PRESENT) != 0:
            return None
        buf = ctypes.create_unicode_buffer(size.value + 2)
        if self.cfg.CM_Get_Device_ID_ListW(None, buf, size.value + 2, CM_GETIDLIST_FILTER_PRESENT) != 0:
            return None
        return {d for d in buf[:size.value].split("\x00") if d}

    def _devices_update(self):
        ids = self._device_ids()
        if ids is None:
            return {}
        out = {
            "dev_total": len(ids),
            "dev_usb": sum(d.upper().startswith(USB_PREFIXES) for d in ids),
            "dev_hid": sum(d.upper().startswith(HID_PREFIXES) for d in ids),
            "dev_bt": sum(d.upper().startswith(BT_PREFIXES) for d in ids),
        }
        if self._devices is not None:
            added, removed = ids - self._devices, self._devices - ids
            with self._lock:
                self._events["dev_added"] += sorted(added)
                self._events["dev_removed"] += sorted(removed)
        self._devices = ids
        return out

    def _top_procs(self):
        if psutil is None:
            return {}
        me = psutil.Process().pid
        procs = []
        for p in psutil.process_iter(["name"]):
            try:
                if p.pid in (0, me):
                    continue
                procs.append((p.cpu_percent(None), p.info["name"] or "?"))
            except (psutil.Error, OSError):
                pass
        procs.sort(reverse=True)
        top = [f"{n}:{c:.0f}" for c, n in procs[:3] if c >= 1.0]
        return {"top_procs": " ".join(top)}

    # --- loop -----------------------------------------------------------------
    def run(self):
        if not self.available:
            return
        readers = [self._power, self._cpu, self._input]
        while not self._stop.is_set():
            vals = {}
            for r in readers:
                try:
                    vals.update(r())
                except Exception:
                    pass
            if self._tick % 2 == 0:
                for r in (self._devices_update, self._top_procs):
                    try:
                        vals.update(r())
                    except Exception:
                        pass
            self._tick += 1
            with self._lock:
                self._vals.update(vals)
            self._stop.wait(self.period_s)

    def snapshot(self):
        with self._lock:
            out = dict(self._vals)
            for k, v in self._events.items():
                out[k] = ";".join(v)[:400]
                self._events[k] = []
        return out

    def stop(self):
        self._stop.set()


# ----------------------------------------------------------------------------
# slow subprocess probe
# ----------------------------------------------------------------------------

WHEA_QUERY = ("*[System[Provider[@Name='Microsoft-Windows-WHEA-Logger'] and "
              "TimeCreated[timediff(@SystemTime) <= 30000]]]")


def parse_netsh_wlan(text):
    """English netsh output. Other UI languages use other labels; unknown fields stay empty."""
    out = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip().lower(), v.strip()
        if k == "state" and "wifi_state" not in out:
            out["wifi_state"] = v
        elif k == "signal":
            m = re.search(r"(\d+)", v)
            if m:
                out["wifi_signal_pct"] = int(m.group(1))
        elif k.startswith("receive rate"):
            out["wifi_rx_mbps"] = v
        elif k.startswith("transmit rate"):
            out["wifi_tx_mbps"] = v
        elif k == "channel":
            out["wifi_channel"] = v
        elif k == "bssid" or k == "ap bssid":
            out["wifi_bssid"] = v
    return out


class SlowProbe(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.available = IS_WINDOWS
        self._lock = threading.Lock()
        self._vals = {}
        self._stop = threading.Event()

    def run(self):
        if not self.available:
            return
        t = 0
        while not self._stop.is_set():
            vals = {}
            if t % 5 == 0 and shutil.which("netsh"):
                code, out = _run(["netsh", "wlan", "show", "interfaces"])
                if code == 0:
                    vals.update(parse_netsh_wlan(out))
            if t % 10 == 0 and shutil.which("powercfg"):
                code, out = _run(["powercfg", "/getactivescheme"])
                m = re.search(r"\(([^)]+)\)\s*$", out.strip())
                if code == 0 and m:
                    vals["power_scheme"] = m.group(1)
            if t % 30 == 0 and shutil.which("wevtutil"):
                code, out = _run(["wevtutil", "qe", "System", f"/q:{WHEA_QUERY}", "/c:200", "/f:text"])
                if code == 0:
                    vals["whea_events_30s"] = len(re.findall(r"^Event\[", out, flags=re.M))
            with self._lock:
                self._vals.update(vals)
            t += 1
            self._stop.wait(1.0)

    def snapshot(self):
        with self._lock:
            return dict(self._vals)

    def stop(self):
        self._stop.set()
