# CPU Radar: can the CPU notice what's next to it?

This is a small experiment kit. It logs how steadily your CPU runs a fixed piece of work, plus whatever power, thermal and frequency counters Windows exposes, a few times a second. You record with and without an object near the machine, then compare the runs.

**Set your expectations first.** A CPU has no sensor that detects nearby objects. Anything that shows up here has to come through an indirect path, such as:

- **Heat:** an object blocks a vent or sits on the chassis, temperature rises, the CPU throttles and work slows down. This is the one most likely to show up.
- **Power:** a phone or another device draws from USB or the charger, or its radio couples into a weak power rail.
- **Interference:** strong EMI near the board causes extra interrupts or errors. On a working machine this is rare and usually tiny.
- **You:** moving your hand, opening the lid or bumping the desk wakes the trackpad, the Wi-Fi or the screen. That alone can produce a "result".

The OS scheduler, background apps, antivirus scans, Turbo Boost and temperature drift all add far more noise than a passive object (a sheet of metal, a phone lying still) normally causes. Getting no result is the most likely outcome, and it is a valid answer.

## Files

| File | What it does |
|---|---|
| `cpu_radar.py` | The logger. `monitor` prints labelled events live. `record` logs one condition. `session` alternates baseline and test blocks. `drill` walks you through triggering each category on purpose. |
| `probes.py` | Reads the Windows signals in background threads (see the table below). |
| `detectors.py` | Turns the signals into labelled events, one category at a time. |
| `detect.py` | Replays a log through the detectors: event list, events per minute by condition, drill scorecard, timeline plot. |
| `analyze.py` | Statistics: compares conditions metric by metric against a noise floor. |

## Requirements

- Windows 10 or 11 with Python 3.9 or newer. No packages are required.
- Optional: `pip install psutil matplotlib`. psutil names the busiest processes when background software is detected, and adds CPU frequency and battery readings. matplotlib is only needed for `--plot`.
- It also runs on macOS and Linux, but only the timing probes work there. All the other signals come from Windows APIs and tools.

## Detecting what disturbed the machine

Every run also labels events as it goes (printed live and saved to `<log>_events.csv`). Run `python detect.py <log> --plot` afterwards to re-label a log and draw a timeline.

| Category | What triggers it | Windows source |
|---|---|---|
| `heat` | Temperature 2 C above its recent median, thermal throttling (% Passive Limit below 100), or clock performance down 8% while temperature rises | Thermal Zone and Processor Information counters |
| `usb` | A USB, storage or HID device added or removed (names the device ID) | Present-device list (`CM_Get_Device_ID_List`), every 2 s |
| `bluetooth` | A Bluetooth device appearing or disappearing, or traffic on a Bluetooth network adapter | Same device list (`BTHENUM`, `BTHLE`), Network Interface counters |
| `power` | Charger plugged or unplugged, charging started or stopped, power plan changed, power meter jumped | `GetSystemPowerStatus`, `powercfg`, Power Meter counters |
| `software` | Other processes using 12+ points more CPU than usual, a long run queue, or a disk burst (names the top processes if psutil is installed) | `GetSystemTimes` minus this script's own CPU time, System and PhysicalDisk counters |
| `wifi` | A traffic burst, signal strength changing by 8+ points, a link rate or channel change, or roaming to another access point | Network Interface counters, `netsh wlan show interfaces` every 5 s |
| `network` | A traffic burst on any other adapter (Ethernet, for example) | Network Interface counters |
| `you` | Keyboard, mouse or touch input | `GetLastInputInfo` |
| `hw_error` | A WHEA corrected hardware error in the System event log | `wevtutil`, every 30 s |
| `jitter` | The timing probes or interrupt rate jumped (robust z-score above 6) | The jitter probes |

A `jitter` event that overlaps another event within 3 seconds is marked as explained by it (`jitter<-software`, for example). **Unexplained jitter** is what's left over: the timing moved and none of the signals above saw a reason. That is where EMI, or anything "radar-like", would have to show up. It is also where every cause this tool can't see ends up, so it is a list of leads, not a detector for EMI. Strong EMI may also show up as WHEA errors or Wi-Fi signal drops, which have their own categories.

Most detectors compare a signal with its own median over the previous minute, so it takes about a minute after starting before they fire. Heat uses a 90-second window because temperatures change slowly.

### Check the detectors on your machine: `drill`

```bat
python cpu_radar.py drill
python detect.py runs\<timestamp>_drill.csv --plot
```

The drill walks through about 9 minutes of blocks. Before each one it tells you what to do (plug in a USB stick, start a download, connect earbuds, unplug the charger, cover the air intake with a cloth, place your test object) and waits for Enter. `detect.py` then prints a scorecard showing whether each category fired during its own block more than during the quiet blocks:

```
Drill scorecard (did the category you triggered fire during its own block?):
  usb          2 event(s),  4.03/min vs quiet  0.00/min   CAUGHT
  heat         1 event(s),  0.67/min vs quiet  0.00/min   CAUGHT
  ...
```

If you can't do a step, just press Enter and leave the machine alone; it will show as missed. Use `--only usb,heat` to run only some steps, and `--time-scale 2` to make every block twice as long. Run `python cpu_radar.py monitor` any time to watch events print live.

## Testing an object (recommended protocol)

Open a terminal in this folder.

```bat
:: 1. Alternate blocks in ONE run: 12 blocks of 30 s (6 baseline, 6 with the object).
::    It pauses before each block so you can place or remove the object, then press Enter.
python cpu_radar.py session --label phone --core 2

:: 2. Analyze it
python analyze.py runs\20261217-101500_phone.csv --plot
python detect.py  runs\20261217-101500_phone.csv --plot
```

Then run a **placebo session**: go through the same steps, but in the "test" blocks put your hand there and take it away again without leaving anything. If the placebo shows an "effect", so will everything else, and that effect is you.

### Why a session and not two separate runs?

If you record a baseline and then a test, any slow drift (the machine warming up, a background update starting) looks like an effect. Alternating blocks spreads that drift evenly across both conditions. If you do use separate runs, give them all the same `--chunk-n` (the logger prints the value it calibrated) and run them back to back:

```bat
python cpu_radar.py record --label baseline --duration 180 --chunk-n 4000
python cpu_radar.py record --label metal    --duration 180 --chunk-n 4000
python cpu_radar.py record --label baseline --duration 180 --chunk-n 4000
python analyze.py runs\ --plot
```

Any run whose label starts with `base` counts as baseline. Every other label is compared against it.

## Tips for cleaner data

- Plug in the charger and use a fixed power plan ("Best performance"). On battery the CPU changes frequency constantly.
- Close browsers, chat apps and anything that syncs. Pause OneDrive and Windows Update if you can.
- Let the machine idle for a few minutes first, so temperature is stable.
- `--core 2` pins the logger to one logical core. Try different cores. Avoid core 0, which handles most interrupts.
- Keep hands, cables and the lid still during a block. The `--settle` delay (5 s by default) skips the moment right after you move something.
- Place the object the same way every time, and note where it is (over the vents, under the CPU, next to the Wi-Fi antenna).

## What gets logged (one row every 0.25 s by default)

**Jitter probes** (`ns_per_iter_*`, `chunk_*`, `gap_*`)

- The script times a fixed integer loop (`chunk_n` iterations) over and over. `ns_per_iter_mean`, `_min` and `_p99` show how long one iteration took. A slower CPU clock, throttling or a busy shared cache raises these. `chunk_cv` measures how uneven the chunks were.
- It also spins on the high-resolution counter (`time.perf_counter_ns`, which is QueryPerformanceCounter on Windows) and records every gap over 5 µs. Those are moments when the thread was interrupted or preempted. `gap_count`, `gap_total_ns` and `gap_max_ns` summarise them.

**Windows counters** (`pc_*`, read once per second through `typeperf`, which needs no admin rights)

- Processor frequency, % processor performance and % utility (these reveal turbo and throttling), interrupts/sec, % interrupt and DPC time, context switches/sec, processor queue length.
- Thermal zone temperature (in kelvin) and % passive limit (100 means no thermal throttling), when the firmware exposes them.
- Power and energy meter readings, on machines that have them (often laptops).
- Bytes/sec, packets/sec and receive errors for every network adapter, and total disk bytes/sec.

Counters that don't exist on your machine are skipped. Checking them adds about 10 to 20 seconds to startup. Values update once a second, so consecutive rows can repeat.

**Derived columns** (`temp_c_max`, `wifi_bytes_sec`, `bt_bytes_sec`, `other_net_bytes_sec`, `power_meter_mw` and others) combine the per-adapter and per-zone counters into one value each. Adapters are sorted by name: "Wi-Fi", "Wireless", "WLAN" or "802.11" count as Wi-Fi, "Bluetooth" as Bluetooth, and virtual adapters are ignored.

**System probe** (once per second): charger state, battery % and charging, CPU used by other processes (`other_cpu_pct`) and by this script, milliseconds since the last keyboard or mouse input. Every 2 seconds: device counts (`dev_total`, `dev_usb`, `dev_hid`, `dev_bt`), the IDs of devices added or removed, and the top 3 other processes by CPU (psutil only).

**Slow probe**: Wi-Fi state, signal %, link rates, channel and access point (every 5 s), the active power plan (every 10 s), and WHEA hardware-error events in the last 30 s (every 30 s).

**psutil** (`ps_*`, if installed): CPU %, frequency, battery % and whether the charger is plugged in.

## Reading the analysis

For each metric, `analyze.py` prints:

| Column | Meaning |
|---|---|
| `baseline`, `<label>` | Mean of the segment means for each condition |
| `diff%` | How much the test condition differs from baseline |
| `d` | Effect size (Cohen's d) on segment means |
| `p(perm)` | Permutation test on segment means: how often a random relabelling gives a difference this large |
| `noise%` | How much the baseline differs between its own first and second half |
| verdict | `DIFFERENT` only if p < 0.01 **and** the effect is more than twice the noise floor |

It compares **segment means, not individual rows**. Rows a quarter of a second apart are not independent, and treating them as independent makes nearly everything look "significant". In a session, each block is one segment. For separate runs, each 10 s slice is one segment (`--segment` changes that). With 6 blocks per condition the smallest possible p is about 0.002, with 5 it is about 0.008, and with 4 or fewer the p < 0.01 bar can't be reached at all.

Use `--all-metrics` to test every column. Keep in mind that testing 30 metrics will turn up one or two at p < 0.05 by chance.

`--plot` writes `plots/timeseries.png` (every metric over time, coloured by condition) and `plots/segments.png` (the segment means that the statistics actually compare). Look at the time series. A real effect switches on and off with the blocks. Drift doesn't.

## If something does show up

1. Repeat it with the blocks reversed, and on another day.
2. Run the placebo session described above.
3. Check whether the temperature, % passive limit or frequency moved too. If they did, the explanation is heat or power, not "radar".
4. Try the object a few centimetres away without touching the machine. An effect that only appears when the object touches the case is mechanical or thermal.

A result that survives all four is interesting, and worth writing down along with the exact placement.

## Known limitations

- The probes run in background threads of the same Python process, so they add a little jitter of their own. It's the same in every condition, but it raises the noise floor.
- `netsh wlan` output is parsed in English. On Windows in another language the Wi-Fi signal columns stay empty. On recent Windows 11 builds, `netsh wlan` may also need Location services turned on to report the access point.
- Bluetooth devices are counted from the present-device list. Some paired devices stay listed while disconnected, so a connection doesn't always change the count. Bluetooth traffic is only visible if it goes through a Bluetooth network adapter, which audio does not.
- Charger and power-plan changes are reliable. The power meter exists only on some laptops.
- The thresholds in `detectors.py` are starting points. If one category fires during the quiet drill blocks, raise its threshold there.

- Python adds its own overhead (the interpreter, garbage collection). That noise is the same in both conditions, but it hides very small effects. A C version of the loop would be more sensitive.
- `typeperf` thermal zones are often ACPI estimates that update slowly, not the actual CPU die temperature. Tools such as HWiNFO can log real sensor values to CSV. You can line those up with this log by timestamp.
- Different Windows builds and CPUs expose different counters, so the columns vary from machine to machine.
