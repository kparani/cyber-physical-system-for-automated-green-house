# TTU Greenhouse Sensor Network — Emulated Testbed

This kit tests the base-station software of the greenhouse system **without any
hardware**, on an ordinary Windows or Mac computer with VS Code.

* The **real logger** (`original/avg_temp.py`, copied unchanged from the GitHub
  repo) runs on your computer instead of the Raspberry Pi.
* A real **MQTT broker** (Mosquitto, or the small built-in broker) runs alongside it.
* A script plays the part of the **ESP32 nodes**. Each virtual node wakes,
  joins Wi-Fi, publishes and sleeps exactly as the firmware in the repo does,
  using the same topics, timing, payload format, `retain=true` and battery
  formula.
* A **fault schedule** is applied during the run: nodes are added and removed,
  a probe is unplugged, Wi-Fi drops, the base station loses power, a battery
  runs flat, and so on.
* The CSV files you get are written by the real logger. Separately, the
  emulator records what actually happened (the true environment and every node
  wake and event), so the logger's output can be checked against it.

The sensor readings are synthetic, and the paper must say so (see
"Writing it up" below). What the testbed demonstrates is that the **software
architecture** behaves as designed: hot-plug, staleness handling, recovery and
scalability.

---

## Folder layout

```
ttu_emulator/
  run_experiment.py        <- start a run (broker + logger + virtual nodes)
  analyze.py               <- turn a finished run into figures and tables
  scalability.py           <- separate stress test of the logger
  scenarios/
    smoke_test.json        <- about 1 hour, checks everything works
    three_day.json         <- the 72-hour experiment for the paper
  original/avg_temp.py     <- the logger from GitHub, unchanged (used by default)
  fixes/avg_temp_fixed.py  <- the same logger with 4 marked fixes (see "Findings")
  testbed/                 <- virtual nodes, environment model, virtual RTC, mini broker
  runs/                    <- every run gets its own folder here
```

---

## Step 1: Install (once)

1. **Python 3.10 or newer.** Get it from python.org. On Windows, tick
   *"Add python.exe to PATH"* during installation.
2. **VS Code** with the *Python* extension.
3. Open this folder in VS Code (*File > Open Folder*), then open a terminal
   (*Terminal > New Terminal*) and run:

   ```
   pip install -r requirements.txt
   ```
   On a Mac, use `pip3` and `python3` in place of `pip` and `python` throughout.

4. **Mosquitto (recommended, optional).** This is the broker the Raspberry Pi
   uses. If it is not installed, the kit automatically falls back to its own
   built-in broker (`testbed/mini_broker.py`), which is fine for the experiment.
   * Windows: install from <https://mosquitto.org/download/>. The installer may
     register a Windows *service* that runs Mosquitto in the background. If that
     service is running, the kit uses it but **cannot restart it**, so the
     "broker restart" fault is skipped. To let the kit manage the broker, open
     PowerShell **as Administrator** and run `net stop mosquitto` before each run.
   * Mac: `brew install mosquitto`. Do not start it with `brew services`; the
     kit starts it itself.

## Step 2: Check the schedule instantly (a few seconds)

```
python run_experiment.py scenarios/three_day.json --dry-run
```
This plays the whole scenario in virtual time, without the broker or the
logger, and prints the event timeline (for example when CL3's battery runs
out). Use it after any edit to a scenario file. Dry runs are saved as
`runs/DRYRUN_...` and are **not** experiment data.

## Step 3: Smoke test (about 1 hour)

```
python run_experiment.py scenarios/smoke_test.json
```
A status line is printed every 10 minutes. When it finishes:
```
python analyze.py
```
(with no argument, `analyze.py` uses the newest run). Open
`runs/smoke_test_.../results/` and check that the figures and `summary.md` look
sensible. If the smoke test works, the 3-day run will too.

## Step 4: Prepare the computer for 3 days

The experiment runs in **real time**, so the computer must stay on and awake
for 72 hours.

* Keep the computer plugged in.
* **Windows:** *Settings > System > Power & battery > Screen and sleep*: set
  "When plugged in, put my device to sleep after" to **Never**. The script
  also asks Windows to stay awake, but set this as well.
* **Mac:** the script runs `caffeinate` automatically. **Do not close the lid**
  (a MacBook sleeps when the lid closes, whatever the settings).
* Turn off automatic restarts for updates for the next 3 days
  (Windows Update > *Pause updates*).
* Do not run anything else that uses port 1883.

If the computer sleeps anyway, the run detects it and records a
`host_clock_jump` event, so the gap is marked rather than hidden.

## Step 5: The 3-day run

```
python run_experiment.py scenarios/three_day.json
```
Leave the VS Code terminal open. You can minimise VS Code. To stop early, press
**Ctrl+C**; everything recorded so far is kept.

Output folder: `runs/three_day_<date>_<time>/`
```
logger_data/                <- the CSVs written by avg_temp.py (same as on the Pi)
    temperature_log.csv  co2_log.csv  light_log.csv  battery_log.csv
    rpi_temperature_log.csv
    grouped_data/Tent_A.csv ... Tent_E.csv
emulator/                   <- what really happened (never seen by the logger)
    truth_tent.csv          true tent mean, every minute
    truth_sensor.csv        true value at each sensor position, every minute
    wakes.csv               every wake of every node and its outcome
    events.csv              every injected fault, with timestamp
logs/                       <- logger and broker console output
run_info.json               <- versions, seed, SHA-256 of avg_temp.py, settings
```

> `rpi_temperature_log.csv` stays empty on Windows and macOS: the logger reads
> the CPU temperature from a Linux-only file. This is expected.

## Step 6: Scalability test (about 35 minutes)

Run it **before or after** the 3-day run, never at the same time:
```
python scalability.py
```
It feeds the real logger message rates equivalent to roughly 60 to 30,000
nodes and records CPU, memory, whether every message is logged, and whether the
5-minute averaging survived (column `averaging_stopped`; see finding 1 below).
`analyze.py` picks the result up as figure 8.

To show the effect of the fixes, run it a second time with the corrected logger:
```
python scalability.py --logger fixes/avg_temp_fixed.py
```
(results go to `runs/scalability/scalability_avg_temp_fixed.csv`).

## Step 7: Analyse

```
python analyze.py runs/three_day_<date>_<time>
```
Results go to `runs/three_day_.../results/`. Each figure is saved as PDF
(vector, for the manuscript) and as a 600-dpi PNG, sized to IEEE column
(3.5 in) or page (7.16 in) width.

| File | Shows |
|---|---|
| `fig1_node_timeline` | every node involved in a fault: reports, when it was in the tent average, when it was held, failed wakes, retained replays |
| `fig2_tentA_average` | Tent A: individual sensors, logger average, true mean, number of sensors used |
| `fig3_inclusion_heatmap` | which temperature sensor was in each 5-minute average (the `devices` audit column) |
| `fig4_staleness` | (a) error of staleness-aware vs naive averaging; (b) RMSE and availability for thresholds 6 min to infinity |
| `fig5_battery` | reported battery per node, the node whose battery runs flat, battery swaps |
| `fig6_base_station` | logger power cut and broker restart: data gap, retained-message replay |
| `fig7_environment` | tent temperature, CO₂ and light over the 3 days |
| `fig8_scalability` | logger CPU and message delivery against number of nodes |
| `fault_table.md` | each injected fault: expected behaviour (from the code) vs observed, pass/fail |
| `summary.md`, `metrics.json` | every number you may quote |

---

## The 3-day fault schedule (`scenarios/three_day.json`)

45 nodes at the start (tents A, B and C, each with 8 temperature, 3 CO₂ and 4
light nodes), switched on one after another over 5 minutes, and 50 by the end.
Sky by calendar day, starting with the day you press Enter: clear, partly
cloudy, overcast, clear. Sunrise is 06:30 and sunset 20:00 on your computer's
clock. Starting in the morning gives three full daytime cycles.

| Time (h) | Event | Shows |
|---|---|---|
| 8 | CT2 misses 3 reports (RF interference) | grace window: node stays in the average |
| 14 | AT3 removed | dropped from the average 35–40 min after its last report |
| 20–44 | BT5 probe disconnected (ESP32 still wakes) | firmware sends nothing, node ages out; rejoins when fixed |
| 26 | AT9 switched on (new sensor) | hot-plug, joins at the next cycle, no configuration |
| 30 | Tent C Wi-Fi outage, 60 min | whole tent held 35 min, then rows stop; recovers |
| 36–42 | BC2 S8 read errors (60 %) | firmware averages the good reads, skips the cycle if all 3 fail |
| 40 | Base station power cut, 10 min | gap, automatic restart, CSVs appended, retained-message replay |
| 46 | Broker restart, 2 min | nodes time out and retry; logger reconnects by itself |
| 48 | Tent D nodes switched on | a new tent appears in `Tent_D.csv` with no code change |
| 50 | AT3 re-installed with fresh battery | recovery, battery counter restarts |
| 52 | Malformed payload `ERR`; unknown device `XT1` | rejected; logged but never averaged |
| ~55 | CL3 battery runs flat | battery reports decline, then the node goes silent |
| 58 | CT1 sends 85.00 °C (DS18B20 power-on value) | known limitation: not filtered |
| 60 | AL2 removed permanently | ages out and stays out |
| 66 | CL3 battery replaced | rejoins, reports a full battery |

You can edit times, nodes and events in the JSON file, then check them with
`--dry-run`. Keep the `seed` the same to reproduce a run exactly.

**Main run vs fixed logger.** Run the 3-day experiment with the **original**
logger: that is the system the paper describes, and its quirks (finding 4,
finding 7) are visible in the figures. If you adopt the fixes, you can repeat
the run with `--logger fixes/avg_temp_fixed.py` and show both.

---

## Writing it up

**Methods (suggested wording, adapt as needed):**

> The base-station software was evaluated in an emulated testbed. The
> unmodified logger (avg_temp.py) and an MQTT broker ran on a desktop
> computer; the DS3231 RTC was replaced by a software stub returning the host
> clock, and the output directory was redirected. N = 45–50 virtual nodes
> reproduced the firmware's wake–publish–sleep behaviour (topics, reporting
> intervals, payload formatting, retained publishing, battery-reporting
> cadence and percentage mapping) and sampled a synthetic tent environment
> (diurnal temperature, light and CO₂ with sensor-specific offsets and noise).
> Over a 72-h run, faults were injected on a predefined schedule (Table X).
> Because the true environment is known, the logger's spatial averages were
> compared with the true tent means.

**Label every figure caption** "(emulated testbed)".

**What the emulation can support:** data handling, hot-plug, staleness and
fault tolerance, recovery after restarts, the audit trail, and logger
scalability.

**What it cannot support** (state these as design values, or as earlier bench
observations, not as results): battery life in days, Wi-Fi range, sensor
accuracy, the CO₂ brown-out fix, and any agronomic result.

**Abstract:** the current text says *"has operated continuously across 50+
nodes spanning three tents"* and gives a 30-plus-day battery life. Unless you
have logs from the real deployment, rephrase these, for example *"validated in
a 72-h emulated testbed of 50 nodes with injected faults"*, and *"30-plus-day
battery life estimated from the duty cycle"*.

**Release** this kit with the paper (for example in the same GitHub repo) so
reviewers can reproduce every figure.

---

## Things the emulation brought to light (check before publishing)

These were found by running the code in the testbed and by reading it
closely. Each should be either fixed or mentioned in the paper.

1. **The 5-minute averaging can stop permanently (logger bug, fixed in
   `fixes/avg_temp_fixed.py`).** `log_grouped()` loops over the shared `state`
   dictionary while the MQTT thread can add a new sensor to it. If a new
   node's first message arrives during that loop, Python raises
   `RuntimeError: dictionary changed size during iteration`. Because the next
   cycle is scheduled at the end of the function, the Tent files then stop for
   good, while the individual logs keep growing, so nothing looks wrong. In the
   scalability test this happened at 100 msg/s. In the field it needs a new
   node to appear at the exact moment of a cycle: rare, but silent and
   permanent until the next reboot.
2. **CO₂ battery always reads 100 %.** The CO₂ node uses 4×AA (about 6 V), but
   the firmware maps 3.0–4.2 V to 0–100 % and the ADC saturates, so the
   reading is clamped at 100 % until the pack is nearly empty.
3. **Li-ion nodes stop at about 25 %.** The firmware maps voltage linearly, so
   the node browns out (around 3.3 V under Wi-Fi load) while still reporting
   roughly 25–30 % charge (seen in this emulation: 25.5–28 % as the last report).
4. **Logger restart re-adds dead sensors for 35 min.** On reconnect the broker
   replays every retained value, including from nodes that died hours ago, and
   the logger treats them as fresh (fixed in `avg_temp_fixed.py`).
5. **85 °C DS18B20 power-on value is not filtered** and enters the tent average.
6. **README vs code:** the CO₂ interval is 2 min in the code (10 min in the
   README); the CO₂ battery comment says 12 h, but 72 wakes × 2 min ≈ 2.4 h; the
   light firmware leaves `BATTERY_EVERY_N_WAKES` empty (does not compile; 72 is
   assumed here); there is no checksum check on the S8 reply, although the README
   says there is.
7. **Night-time light:** when the light average is exactly 0 the logger writes an
   empty cell (Python treats 0 as false; fixed in `avg_temp_fixed.py`).
8. **L7805 on 4×AA:** a 7805 needs about 7 V input, and 4×AA gives 6 V or less,
   so the S8 may receive under its 4.5 V minimum (hardware, not modelled here).

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `ModuleNotFoundError: paho` | `pip install -r requirements.txt` (Mac: `pip3`) |
| `ValueError: Unsupported callback API version` | `pip install paho-mqtt==1.6.1` |
| `python` not found (Windows) | try `py` instead of `python` |
| "broker: external (already running on port 1883)" | another broker is running; stop it (`net stop mosquitto` as Administrator on Windows) to enable the broker-restart fault |
| Figures missing `fig8_scalability` | run `python scalability.py`, then `analyze.py` again |
| Computer slept during the run | see `host_clock_jump` rows in `emulator/events.csv`; for clean figures, re-run |
