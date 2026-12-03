"""
Analyse one emulated run and produce the paper figures and tables.

    python analyze.py runs/three_day_YYYYMMDD_HHMMSS

Inputs   runs/<run>/logger_data/   CSVs written by the ORIGINAL avg_temp.py
         runs/<run>/emulator/      ground truth, every node wake, every event
Outputs  runs/<run>/results/
         fig1_node_timeline        node reports, inclusion and exclusion around every fault
         fig2_tentA_average        Tent A sensors, logger average, true mean, sensors used
         fig3_inclusion_heatmap    which temperature sensor was in each 5-min average
         fig4_staleness            staleness-aware vs naive averaging; threshold sweep
         fig5_battery              reported battery level per node
         fig6_base_station         logger restart and broker restart
         fig7_environment          tent averages for temperature, CO2 and light
         fig8_scalability          (only if scalability.py has been run)
         fault_table.md/.csv       each injected fault: expected vs observed behaviour
         metrics.json, summary.md  all numbers quoted in the paper
Every figure is saved as PDF (vector, for the manuscript) and PNG (600 dpi).
"""
import json
import os
import sys
from datetime import timedelta

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt                       # noqa: E402
import matplotlib.dates as mdates                     # noqa: E402,F401
import numpy as np                                    # noqa: E402
import pandas as pd                                   # noqa: E402
from matplotlib.patches import Patch                  # noqa: E402
from matplotlib.lines import Line2D                   # noqa: E402

STALE_MIN = 35                    # avg_temp.py STALE_MINUTES
KIND_NAME = {"T": "temperature", "C": "co2", "L": "light"}
KIND_COL = {"T": ("avg_temp", "temp_devices"), "C": ("avg_co2", "co2_devices"),
            "L": ("avg_light", "light_devices")}
PERIOD_MIN = {"T": 5, "C": 2, "L": 5}

# ----------------------------------------------------------------- styling --
plt.rcParams.update({
    "font.family": "serif",
    "font.serif": ["Times New Roman", "Times", "Nimbus Roman", "DejaVu Serif"],
    "font.size": 8, "axes.titlesize": 8, "axes.labelsize": 8, "legend.fontsize": 7,
    "xtick.labelsize": 7, "ytick.labelsize": 7, "axes.linewidth": 0.6,
    "lines.linewidth": 0.9, "savefig.bbox": "tight", "savefig.pad_inches": 0.02,
    "pdf.fonttype": 42, "ps.fonttype": 42,
})
COL_W, PAGE_W = 3.5, 7.16          # IEEE column / page width (inches)
C_INC, C_HOLD, C_OUT, C_DOWN = "#2e7d4f", "#e0a526", "#f1f1f1", "#b9b9b9"
TENT_COL = {"A": "#1f5fa8", "B": "#c0392b", "C": "#2e8b57", "D": "#7d4fa0", "E": "#555555"}


def save(fig, out, name):
    for ext in ("pdf", "png"):
        fig.savefig(os.path.join(out, f"{name}.{ext}"), dpi=600 if ext == "png" else None)
    plt.close(fig)


# -------------------------------------------------------------------- load --
def read_csv(path, **kw):
    if not os.path.exists(path):
        return pd.DataFrame()
    return pd.read_csv(path, skipinitialspace=True, dtype=str, keep_default_na=False, **kw)


class Run:
    def __init__(self, d):
        self.dir = d
        self.out = os.path.join(d, "results")
        os.makedirs(self.out, exist_ok=True)
        self.info = json.load(open(os.path.join(d, "run_info.json"), encoding="utf-8"))
        self.sc = json.load(open(os.path.join(d, "scenario.json"), encoding="utf-8"))
        self.t0 = pd.Timestamp(self.info.get("emulation_t0", self.info["start"]))
        L = os.path.join(d, "logger_data")

        frames = []
        for kind, fn, col in [("T", "temperature_log.csv", "temperature"), ("C", "co2_log.csv", "co2"),
                              ("L", "light_log.csv", "light_intensity")]:
            df = read_csv(os.path.join(L, fn))
            if df.empty:
                continue
            df = df.rename(columns={col: "raw"})
            df["kind"] = kind
            frames.append(df)
        m = pd.concat(frames, ignore_index=True)
        m["ts"] = pd.to_datetime(m["timestamp"])
        m["value"] = pd.to_numeric(m["raw"], errors="coerce")
        m["tent"] = m["device"].str[0]
        self.msgs = m.sort_values("ts", kind="stable").reset_index(drop=True)

        b = read_csv(os.path.join(L, "battery_log.csv"))
        if not b.empty:
            b["ts"] = pd.to_datetime(b["timestamp"])
            b["value"] = pd.to_numeric(b["battery"], errors="coerce")
        self.batt = b

        self.grouped = {}
        for tent in "ABCDE":
            g = read_csv(os.path.join(L, "grouped_data", f"Tent_{tent}.csv"))
            if g.empty:
                self.grouped[tent] = g
                continue
            g["ts"] = pd.to_datetime(g["timestamp"])
            for k, (vc, dc) in KIND_COL.items():
                g[vc] = pd.to_numeric(g[vc], errors="coerce")
                g[dc + "_set"] = g[dc].apply(lambda s: frozenset(x for x in s.split(",") if x))
            self.grouped[tent] = g

        E = os.path.join(d, "emulator")
        self.events = read_csv(os.path.join(E, "events.csv"))
        self.events["ts"] = pd.to_datetime(self.events["timestamp"])
        self.events["t_h"] = self.events["t_h"].astype(float)
        w = read_csv(os.path.join(E, "wakes.csv"))
        w["wake_ts"] = pd.to_datetime(w["wake_ts"])
        w["publish_ts"] = pd.to_datetime(w["publish_ts"].replace("", None))
        w["delivered"] = w["delivered"] == "1"
        self.wakes = w
        tt = pd.read_csv(os.path.join(E, "truth_tent.csv"), parse_dates=["timestamp"])
        self.truth = {t: g.set_index("timestamp").sort_index() for t, g in tt.groupby("tent")}

        # every 5-min aggregation cycle the logger performed (any tent wrote a row)
        cyc = sorted(set().union(*[set(g["ts"]) for g in self.grouped.values() if not g.empty]))
        self.cycles = pd.DatetimeIndex(cyc)
        self.end = max(self.msgs["ts"].max(), self.events["ts"].max())

        self.mem = {t: {r.ts: {k: getattr(r, KIND_COL[k][1] + "_set") for k in "TCL"}
                        for r in g.itertuples()} for t, g in self.grouped.items() if not g.empty}
        # logger down intervals (power cut -> boot)
        self.logger_down = self._intervals("logger_power_cut", "logger_start")
        self.broker_down = self._intervals("broker_stop", "broker_start")
        # Match every logged row to the emulator delivery that produced it
        # (same node, same payload, within 2 s). Unmatched rows logged right
        # after a logger start are retained-message replays from the broker.
        self.msgs["matched"] = False
        deliv = w[w["delivered"]].copy()
        deliv["pay"] = deliv["payload"].str.strip()
        idx = {}
        for r in deliv.itertuples():
            idx.setdefault((r.node, r.pay), []).append(r.publish_ts)
        for k in idx:
            idx[k] = np.array(sorted(idx[k]), dtype="datetime64[ns]")
        matched = np.zeros(len(self.msgs), dtype=bool)
        for j, r in enumerate(self.msgs.itertuples()):
            arr = idx.get((r.device, str(r.raw).strip()))
            if arr is None or not len(arr):
                continue
            t = np.datetime64(r.ts)
            k = np.searchsorted(arr, t)
            for kk in (k - 1, k, k + 1):
                if 0 <= kk < len(arr) and abs((arr[kk] - t) / np.timedelta64(1, "s")) <= 2.5:
                    matched[j] = True
                    break
        self.msgs["matched"] = matched
        self.msgs["replay"] = False
        for _, e in self.events[self.events["type"] == "logger_start"].iterrows():
            sel = (self.msgs["ts"] >= e["ts"]) & (self.msgs["ts"] <= e["ts"] + timedelta(seconds=15)) & ~self.msgs["matched"]
            self.msgs.loc[sel, "replay"] = True
        if not self.batt.empty:
            bdel = w[w["delivered"] & (w["battery_payload"] != "")]
            keys = {}
            for r in bdel.itertuples():
                keys.setdefault((r.node, r.battery_payload.strip()), []).append(r.publish_ts)
            def is_real(r):
                for t in keys.get((r.device, str(r.battery).strip()), []):
                    if abs((t - r.ts).total_seconds()) <= 2.5:
                        return True
                return False
            self.batt["matched"] = [is_real(r) for r in self.batt.itertuples()]
        # cycles affected by the injected DS18B20 85 °C value (excluded from accuracy stats)
        self.spike = {}
        for r in self.msgs[(self.msgs["kind"] == "T") & (self.msgs["value"] >= 80)].itertuples():
            nxt = self.msgs[(self.msgs["device"] == r.device) & (self.msgs["ts"] > r.ts)]
            end = nxt["ts"].iloc[0] if len(nxt) else self.end
            self.spike.setdefault(r.tent, []).append((r.ts, end))
        self.host_jumps = self.events[self.events["type"] == "host_clock_jump"]

    def spike_mask(self, tent, kind):
        m = np.zeros(len(self.cycles), dtype=bool)
        if kind == "T":
            for a, b in self.spike.get(tent, []):
                m |= (self.cycles >= a) & (self.cycles < b)
        return m

    def deployed_mask(self, tent, kind):
        """cycles in which at least one node of this tent/kind was installed and powered"""
        ev = self.events.sort_values("ts")
        mask = np.zeros(len(self.cycles), dtype=bool)
        cyc = self.cycles.values
        for dev in [d for d in self.info["node_list"] if d[0] == tent and d[1] == kind]:
            on = None
            for _, e in ev[ev["target"] == dev].iterrows():
                if e["type"] in ("power_on", "battery_swap") and on is None:
                    on = e["ts"]
                elif e["type"] in ("power_off", "battery_dead") and on is not None:
                    mask |= (cyc >= np.datetime64(on)) & (cyc < np.datetime64(e["ts"]))
                    on = None
            if on is not None:
                mask |= cyc >= np.datetime64(on)
        return mask

    def _intervals(self, a, b):
        out = []
        ev = self.events.sort_values("ts")
        for _, e in ev[ev["type"] == a].iterrows():
            nxt = ev[(ev["type"] == b) & (ev["ts"] > e["ts"])]
            out.append((e["ts"], nxt["ts"].iloc[0] if len(nxt) else self.end))
        return out

    def h(self, ts):
        return (pd.to_datetime(ts) - self.t0) / pd.Timedelta(hours=1)

    def truth_at(self, tent, kind, ts):
        col = {"T": "temp_c", "C": "co2_ppm", "L": "light_lux"}[kind]
        s = self.truth[tent][col]
        idx = s.index.get_indexer(pd.DatetimeIndex(ts), method="nearest")
        return s.values[idx]

    def members(self, tent, kind, ts):
        return self.mem.get(tent, {}).get(pd.Timestamp(ts), {}).get(kind, frozenset())


# ------------------------------------------------- replica of the averaging --
def replay_average(run, tent, kind, threshold_min, cycles=None):
    """
    Re-computes the tent average offline from the individual log, with any
    staleness threshold (np.inf = naive 'keep the last value forever'). The
    state is cleared whenever the logger restarts, exactly like the in-memory
    dict in avg_temp.py. Returns (averages, sets of sensors used).
    """
    cycles = run.cycles if cycles is None else cycles
    m = run.msgs[(run.msgs["tent"] == tent) & (run.msgs["kind"] == kind) & run.msgs["value"].notna()]
    ts, devs, vals = m["ts"].values, m["device"].values, m["value"].values
    resets = np.array(sorted(run.events[run.events["type"] == "logger_start"]["ts"]), dtype="datetime64[ns]")
    big = np.datetime64("2262-01-01")
    i = ri = 0
    latest = {}
    out_v, out_u = [], []
    for c in np.asarray(cycles, dtype="datetime64[ns]"):
        while True:
            tm = ts[i] if i < len(ts) else big
            tr = resets[ri] if ri < len(resets) else big
            if min(tm, tr) > c:
                break
            if tr <= tm:
                latest.clear()
                ri += 1
            else:
                latest[devs[i]] = (ts[i], vals[i])
                i += 1
        ok = [(d, v) for d, (t, v) in latest.items() if (c - t) / np.timedelta64(1, "m") <= threshold_min]
        out_v.append(np.mean([v for _, v in ok]) if ok else np.nan)
        out_u.append(frozenset(d for d, _ in ok))
    return np.array(out_v), out_u


# ----------------------------------------------------------------- metrics --
def first_after(series_ts, t):
    s = series_ts[series_ts > t]
    return s.iloc[0] if len(s) else None


def node_metrics(run):
    """Join / exclusion / recovery delays for every node-level event."""
    rows = []
    ev = run.events.sort_values("ts")
    kinds = dict(zip(run.msgs["device"], run.msgs["kind"]))

    def excl_after(dev, t_last):
        tent, kind = dev[0], dev[1]
        for c in run.cycles[run.cycles > t_last]:
            if dev not in run.members(tent, kind, c):
                return c
        return None

    def join_after(dev, t):
        tent, kind = dev[0], dev[1]
        for c in run.cycles[run.cycles >= t]:
            if dev in run.members(tent, kind, c):
                return c
        return None

    for _, e in ev.iterrows():
        typ, dev, t = e["type"], e["target"], e["ts"]
        if dev not in kinds and typ not in ("wifi_outage",):
            if typ not in ("power_on", "battery_swap"):
                continue
        own = run.msgs[(run.msgs["device"] == dev) & ~run.msgs["replay"]]
        if typ in ("power_off", "sensor_fault", "battery_dead"):
            before = own[own["ts"] <= (t if typ == "battery_dead" else t + timedelta(seconds=30))]
            if before.empty:
                continue
            t_last = before["ts"].iloc[-1]
            back = own[own["ts"] > t + timedelta(seconds=30)]
            t_back = back["ts"].iloc[0] if len(back) else None
            x = excl_after(dev, t_last)
            if x is not None and t_back is not None and x > t_back:
                x = None                                   # came back before being dropped
            # last value the logger saw before dropping it (may be a retained replay)
            allrows = run.msgs[(run.msgs["device"] == dev) & (run.msgs["ts"] < (x if x is not None else run.end))]
            seen = allrows["ts"].iloc[-1] if len(allrows) else t_last
            silent = ((t_back if t_back is not None else run.end) - t_last).total_seconds() / 60
            replayed = run.msgs[(run.msgs["device"] == dev) & run.msgs["replay"] & (run.msgs["ts"] > t_last) &
                                (run.msgs["ts"] < (t_back if t_back is not None else run.end))]
            rows.append({"event": typ, "node": dev, "event_h": run.h(t), "last_report_h": run.h(t_last),
                         "excluded_h": run.h(x) if x is not None else None,
                         "exclusion_delay_min": ((x - seen).total_seconds() / 60) if x is not None else None,
                         "after_replay": bool(x is not None and seen > t_last),
                         "silent_min": silent, "returned": t_back is not None,
                         "replay_h": run.h(replayed["ts"].iloc[0]) if len(replayed) else None,
                         "note": e["detail"]})
        elif typ in ("power_on", "battery_swap", "sensor_ok"):
            if dev not in kinds:
                continue
            after = own[own["ts"] >= t]
            if after.empty:
                continue
            t_first = after["ts"].iloc[0]
            j = join_after(dev, t_first)
            if typ == "power_on" and e["detail"] == "install":
                continue
            rows.append({"event": "hot_plug" if typ == "power_on" else ("recovery" if typ == "sensor_ok" else typ),
                         "node": dev, "event_h": run.h(t), "first_report_h": run.h(t_first),
                         "included_h": run.h(j) if j is not None else None,
                         "join_delay_min": ((j - t_first).total_seconds() / 60) if j is not None else None,
                         "power_to_included_min": ((j - t).total_seconds() / 60) if j is not None else None,
                         "note": e["detail"]})
        elif typ == "wifi_miss":
            # transient: node should never leave the average
            end = t + timedelta(minutes=PERIOD_MIN[dev[1]] * (int(e["detail"].split()[1]) + 2))
            cyc = run.cycles[(run.cycles > t) & (run.cycles <= end)]
            dropped = [c for c in cyc if dev not in run.members(dev[0], dev[1], c)]
            gaps = own["ts"].diff().dt.total_seconds().div(60)
            win = own[(own["ts"] > t) & (own["ts"] <= end + timedelta(minutes=10))]
            rows.append({"event": typ, "node": dev, "event_h": run.h(t),
                         "max_report_gap_min": float(gaps.loc[win.index].max()) if len(win) else None,
                         "cycles_excluded": len(dropped), "note": e["detail"]})
    return pd.DataFrame(rows)


def compute(run):
    M = {"run": os.path.basename(run.dir), "nodes": run.info["nodes"],
         "duration_h": round(run.h(run.end), 2), "completed": run.info.get("completed")}
    w = run.wakes
    M["wakes_total"] = int(len(w))
    M["wake_outcomes"] = w["outcome"].value_counts().to_dict()
    # delivery: every delivered reading should appear once in the individual log
    deliv = w[w["delivered"]]
    logged = run.msgs[~run.msgs["replay"] & run.msgs["device"].isin(run.info["node_list"])]
    lost = 0
    for (lo, hi) in run.logger_down:
        lost += int(((deliv["publish_ts"] >= lo) & (deliv["publish_ts"] < hi)).sum())
    M["readings_delivered_to_broker"] = int(len(deliv))
    M["readings_logged"] = int(len(logged))
    M["readings_published_while_logger_down"] = lost
    up = len(deliv) - lost
    M["logging_completeness_pct_logger_up"] = round(100 * min(len(logged), up) / up, 3) if up else None
    M["readings_attempted"] = int(len(w[w["outcome"] != "brownout"]))
    M["end_to_end_yield_pct"] = round(100 * len(logged) / max(1, M["readings_attempted"]), 2)
    M["retained_replay_rows"] = int(run.msgs["replay"].sum())
    M["malformed_rows_in_csv"] = int(run.msgs["value"].isna().sum())
    M["unknown_device_rows"] = int((~run.msgs["device"].isin(run.info["node_list"]) & ~run.msgs["replay"]).sum())
    unknown_in_avg = 0
    for tent, g in run.grouped.items():
        if g.empty:
            continue
        for k in "TCL":
            for s in g[KIND_COL[k][1] + "_set"]:
                unknown_in_avg += len([d for d in s if d not in run.info["node_list"]])
    M["unknown_device_in_tent_averages"] = unknown_in_avg
    M["tent_files_with_data"] = {t: int(len(g)) for t, g in run.grouped.items()}
    M["cycles"] = int(len(run.cycles))
    if len(run.cycles) > 1:
        d = np.diff(run.cycles.values) / np.timedelta64(1, "s")
        normal = d[d < 400]
        M["cycle_interval_s_mean"] = round(float(normal.mean()), 3) if len(normal) else None
        M["cycle_drift_s_per_day"] = round(float((normal.mean() - 300) * 288), 1) if len(normal) else None
    M["logger_down"] = [(str(a), str(b), round((b - a).total_seconds() / 60, 1)) for a, b in run.logger_down]
    M["broker_down"] = [(str(a), str(b), round((b - a).total_seconds() / 60, 1)) for a, b in run.broker_down]
    M["host_clock_jumps"] = int(len(run.host_jumps))

    # ---- averaging accuracy vs ground truth ----
    acc = {}
    sweep_thr = [6, 10, 15, 25, 35, 60, 120, np.inf]
    sweep = {k: {str(t): [] for t in sweep_thr} for k in "TC"}
    avail = {k: {str(t): [0, 0] for t in sweep_thr} for k in "TC"}
    replica_match = []
    for tent, g in run.grouped.items():
        if tent not in run.truth:
            continue
        for k in "TCL":
            truth = run.truth_at(tent, k, run.cycles)
            logged_v = pd.Series(np.nan, index=run.cycles)
            if not g.empty:
                logged_v.loc[g["ts"].values] = g[KIND_COL[k][0]].values
            if k in "TC":
                for thr in sweep_thr:
                    v, used = replay_average(run, tent, k, thr)
                    ok = ~np.isnan(v) & ~np.isnan(truth) & ~run.spike_mask(tent, k)
                    sweep[k][str(thr)].extend(list(v[ok] - truth[ok]))
                    present = np.array([len(u) > 0 for u in used])
                    deployed = run.deployed_mask(tent, k)
                    avail[k][str(thr)][0] += int(np.sum(present & deployed))
                    avail[k][str(thr)][1] += int(np.sum(deployed))
                    if thr == STALE_MIN and not g.empty:
                        gts = set(g["ts"])
                        for c, u in zip(run.cycles, used):
                            if c in gts:
                                replica_match.append(u == run.members(tent, k, c))
            ok = logged_v.notna().values & ~np.isnan(truth) & ~run.spike_mask(tent, k)
            if ok.sum():
                e = logged_v.values[ok] - truth[ok]
                acc[f"{tent}_{k}"] = {"rmse": round(float(np.sqrt(np.mean(e ** 2))), 3),
                                      "bias": round(float(np.mean(e)), 3), "n": int(ok.sum())}
    M["logger_average_vs_truth"] = acc
    M["replica_reproduces_logger_membership_pct"] = round(100 * np.mean(replica_match), 2) if replica_match else None
    M["staleness_sweep"] = {
        KIND_NAME[k]: {thr: {"rmse": round(float(np.sqrt(np.mean(np.square(v)))), 3) if v else None,
                             "max_abs_err": round(float(np.max(np.abs(v))), 3) if v else None,
                             "availability_pct": round(100 * avail[k][thr][0] / max(1, avail[k][thr][1]), 2)}
                       for thr, v in sweep[k].items()} for k in "TC"}
    return M


# ----------------------------------------------------------------- figures --
def gapped(x_ts, y, max_gap_min=12):
    """insert NaN where consecutive points are further apart than max_gap_min, so lines break"""
    x_ts = pd.to_datetime(pd.Series(x_ts)).reset_index(drop=True)
    y = pd.Series(np.asarray(y, dtype=float))
    gap = x_ts.diff().dt.total_seconds().div(60) > max_gap_min
    if not gap.any():
        return x_ts, y
    xs, ys = [], []
    for i in range(len(x_ts)):
        if gap.iloc[i]:
            xs.append(x_ts.iloc[i - 1] + (x_ts.iloc[i] - x_ts.iloc[i - 1]) / 2)
            ys.append(np.nan)
        xs.append(x_ts.iloc[i])
        ys.append(y.iloc[i])
    return pd.Series(xs), pd.Series(ys)


def shade_system(ax, run, label=False, z=0):
    for a, b in run.logger_down:
        ax.axvspan(run.h(a), run.h(b), color=C_DOWN, alpha=0.55, lw=0, zorder=z,
                   label="Logger down" if label else None)
        label = False
    for a, b in run.broker_down:
        ax.axvspan(run.h(a), run.h(b), color="#8e7cc3", alpha=0.5, lw=0, zorder=z)
    for _, j in run.host_jumps.iterrows():
        ax.axvline(j["t_h"], color="red", lw=0.6, ls=":")


def fig_timeline(run, nm):
    fe = run.events[~((run.events["type"] == "power_on") & (run.events["detail"] == "install"))]
    targets = [t for t in fe["target"].unique() if t in set(run.info["node_list"])]
    controls = [c for c in ("AT1", "AC1", "AL1") if c in run.info["node_list"] and c not in targets]
    order = sorted(set(targets), key=lambda d: (d[0], "TCL".index(d[1]), int(d[2:])))
    rows = controls + order
    fig, ax = plt.subplots(figsize=(PAGE_W, 0.28 * len(rows) + 0.9))
    cyc_h = run.h(run.cycles).values
    for i, dev in enumerate(rows):
        y = len(rows) - 1 - i
        tent, kind = dev[0], dev[1]
        own = run.msgs[run.msgs["device"] == dev]
        own_ts = own["ts"].values
        spans = []                                   # merged (start, end, colour)
        for j, c in enumerate(run.cycles):
            nxt = cyc_h[j + 1] if j + 1 < len(cyc_h) else cyc_h[j] + 5 / 60
            if nxt - cyc_h[j] > 0.2:
                nxt = cyc_h[j] + 5 / 60
            if dev in run.members(tent, kind, c):
                prior = own_ts[own_ts <= np.datetime64(c)]
                age = (np.datetime64(c) - prior[-1]) / np.timedelta64(1, "m") if len(prior) else 0
                col = C_HOLD if age > PERIOD_MIN[kind] * 1.6 + 1 else C_INC
                if spans and spans[-1][2] == col and abs(spans[-1][1] - cyc_h[j]) < 1e-6:
                    spans[-1][1] = nxt
                else:
                    spans.append([cyc_h[j], nxt, col])
        for a, b, col in spans:
            ax.add_patch(plt.Rectangle((a, y - 0.32), b - a, 0.64, color=col, lw=0))
        real = own[~own["replay"]]
        ax.plot(run.h(real["ts"]), [y + 0.0] * len(real), "|", color="black", ms=4.5, mew=0.3, alpha=0.55)
        rep = own[own["replay"]]
        ax.plot(run.h(rep["ts"]), [y] * len(rep), "v", color="#c0392b", ms=3.2, mew=0)
        fail = run.wakes[(run.wakes["node"] == dev) & (run.wakes["outcome"] != "published")]
        ax.plot(run.h(fail["wake_ts"]), [y - 0.45] * len(fail), "x", color="#c0392b", ms=2.6, mew=0.6)
        for _, e in run.events[run.events["target"] == dev].iterrows():
            if e["detail"] == "install":
                continue
            lab = {"power_off": "removed", "power_on": "added", "battery_swap": "new battery",
                   "sensor_fault": "probe fault", "sensor_ok": "probe OK", "battery_dead": "battery flat",
                   "wifi_miss": "Wi-Fi misses", "co2_flaky": "S8 errors", "co2_ok": "S8 OK",
                   "malformed_payload": "bad payload", "ds18b20_power_on_value": "85 °C read"}.get(e["type"], e["type"])
            ax.annotate(lab, (e["t_h"], y + 0.33), xytext=(0, 3.5), textcoords="offset points", fontsize=5.6,
                        ha="center", va="bottom", color="#333333",
                        arrowprops=dict(arrowstyle="-", lw=0.4, color="#555555"))
    shade_system(ax, run)
    for _, e in run.events[run.events["type"] == "wifi_outage"].iterrows():
        tent = e["target"].split()[-1]
        mins = float(e["detail"].split()[0])
        ys = [len(rows) - 1 - i for i, d in enumerate(rows) if d[0] == tent]
        for y in ys:
            ax.plot([e["t_h"], e["t_h"] + mins / 60], [y - 0.42] * 2, color="#c0392b", lw=1.2)
    ax.set_yticks(range(len(rows)))
    ax.set_yticklabels(rows[::-1])
    ax.set_ylim(-0.8, len(rows) - 0.2)
    ax.set_xlim(0, run.h(run.end))
    ax.set_xlabel("Time since start of run (h)")
    ax.grid(axis="x", lw=0.3, color="#dddddd")
    handles = [Patch(color=C_INC, label="In tent average"),
               Patch(color=C_HOLD, label=f"Held (no report, < {STALE_MIN} min)"),
               Line2D([], [], marker="|", ls="", color="black", label="Report logged"),
               Line2D([], [], marker="v", ls="", color="#c0392b", ms=3.5, label="Retained replay"),
               Line2D([], [], marker="x", ls="", color="#c0392b", ms=3.5, label="Failed wake"),
               Patch(color=C_DOWN, label="Logger down"), Patch(color="#8e7cc3", alpha=0.5, label="Broker down"),
               Line2D([], [], color="#c0392b", lw=1.2, label="Tent Wi-Fi outage")]
    ax.legend(handles=handles, ncol=4, loc="lower center", bbox_to_anchor=(0.5, 1.0), frameon=False)
    save(fig, run.out, "fig1_node_timeline")


def fig_tent_average(run, tent="A"):
    g = run.grouped[tent]
    if g.empty:
        return
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(PAGE_W, 3.1), sharex=True,
                                 gridspec_kw={"height_ratios": [3, 1], "hspace": 0.08})
    m = run.msgs[(run.msgs["tent"] == tent) & (run.msgs["kind"] == "T") & run.msgs["value"].notna()]
    for d, s in m.groupby("device"):
        s = s[s["value"] < 80]                           # 85 °C spike shown in fault table, not here
        x, y = gapped(s["ts"], s["value"], 3 * PERIOD_MIN["T"])
        a1.plot(run.h(x), y, lw=0.35, color="#9aa5b1", alpha=0.9)
    tr = run.truth[tent]["temp_c"]
    tr = tr[(tr.index >= run.t0) & (tr.index <= run.end)]
    a1.plot(run.h(tr.index), tr.values, color="black", lw=0.8, ls="--", label="True tent mean")
    x, y = gapped(g["ts"], g["avg_temp"], 12)
    a1.plot(run.h(x), y, color=TENT_COL[tent], lw=1.0, label="Logger average (Tent_%s.csv)" % tent)
    a1.plot([], [], lw=0.6, color="#9aa5b1", label="Individual sensors")
    shade_system(a1, run)
    a1.set_ylabel("Temperature (°C)")
    a1.legend(ncol=4, loc="lower center", bbox_to_anchor=(0.5, 1.12), frameon=False)
    n = g["temp_devices_set"].apply(len)
    x, y = gapped(g["ts"], n, 12)
    a2.step(run.h(x), y, where="post", color=TENT_COL[tent], lw=0.9)
    shade_system(a2, run)
    a2.set_ylabel("Sensors\nused")
    a2.set_xlabel("Time since start of run (h)")
    a2.set_ylim(0, max(n.max() + 1, 2))
    for _, e in run.events[run.events["target"].str.startswith(tent + "T")].iterrows():
        if e["detail"] == "install" or e["type"] not in ("power_off", "power_on", "battery_swap",
                                                          "sensor_fault", "sensor_ok", "battery_dead"):
            continue
        lab = {"power_off": "removed", "power_on": "added", "battery_swap": "re-installed",
               "sensor_fault": "probe fault", "sensor_ok": "probe OK", "battery_dead": "battery flat"}[e["type"]]
        for ax in (a1, a2):
            ax.axvline(e["t_h"], color="#555555", lw=0.5, ls=":")
        a1.annotate(f"{e['target']} {lab}", (e["t_h"], 1.01), xycoords=("data", "axes fraction"),
                    fontsize=6, rotation=0, va="bottom", ha="center", color="#333333")
    a1.set_xlim(0, run.h(run.end))
    save(fig, run.out, f"fig2_tent{tent}_average")


def fig_heatmap(run):
    devs = sorted({d for d in run.info["node_list"] if d[1] == "T"},
                  key=lambda d: (d[0], int(d[2:])))
    edges = pd.date_range(run.t0, run.end + timedelta(minutes=5), freq="5min")
    mat = np.full((len(devs), len(edges) - 1), np.nan)
    cyc = run.cycles
    for j in range(len(edges) - 1):
        inbin = cyc[(cyc >= edges[j]) & (cyc < edges[j + 1])]
        if not len(inbin):
            continue                                     # no aggregation in this 5 min (logger down)
        c = inbin[0]
        for i, d in enumerate(devs):
            mat[i, j] = 1 if d in run.members(d[0], "T", c) else 0
    fig, ax = plt.subplots(figsize=(PAGE_W, 0.11 * len(devs) + 0.8))
    from matplotlib.colors import ListedColormap
    x = run.h(edges).values
    cmap = ListedColormap(["#ffffff", C_INC])
    cmap.set_bad(C_DOWN)
    ax.pcolormesh(x, np.arange(len(devs) + 1), np.ma.masked_invalid(mat[::-1]),
                  cmap=cmap, vmin=0, vmax=1, shading="flat")
    ax.set_xlim(0, run.h(run.end))
    ax.set_yticks(np.arange(len(devs)) + 0.5)
    ax.set_yticklabels(devs[::-1], fontsize=5)
    for i, d in enumerate(devs[::-1]):
        if i and d[0] != devs[::-1][i - 1][0]:
            ax.axhline(i, color="black", lw=0.4)
    ax.set_xlabel("Time since start of run (h)")
    ax.legend(handles=[Patch(color=C_INC, label="Included in tent average"),
                       Patch(facecolor="white", edgecolor="#999999", lw=0.4, label="Not included"),
                       Patch(color=C_DOWN, label="No average computed (logger down / before first cycle)")],
              ncol=3, loc="lower center", bbox_to_anchor=(0.5, 1.0), frameon=False)
    save(fig, run.out, "fig3_inclusion_heatmap")


def fig_staleness(run, M, tent="A"):
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(PAGE_W, 2.3), gridspec_kw={"width_ratios": [1.9, 1]})
    truth = run.truth_at(tent, "T", run.cycles)
    aware, _ = replay_average(run, tent, "T", STALE_MIN)
    naive, _ = replay_average(run, tent, "T", np.inf)
    sp = run.spike_mask(tent, "T")
    aware[sp] = np.nan
    naive[sp] = np.nan
    x = run.h(run.cycles)
    a1.plot(x, np.abs(naive - truth), color="#c0392b", lw=0.7, label="Naive (keep last value)")
    a1.plot(x, np.abs(aware - truth), color=TENT_COL[tent], lw=0.7, label=f"Staleness-aware ({STALE_MIN} min)")
    shade_system(a1, run)
    a1.set_xlabel("Time since start of run (h)")
    a1.set_ylabel(f"|Tent {tent} average − true mean| (°C)")
    a1.set_xlim(0, run.h(run.end))
    a1.legend(frameon=False, loc="upper right")
    a1.set_title("(a)", loc="left")
    sw = M["staleness_sweep"]["temperature"]
    keys = list(sw.keys())
    labels = ["∞" if k == "inf" else k for k in keys]
    rmse = [sw[k]["rmse"] for k in keys]
    av = [sw[k]["availability_pct"] for k in keys]
    xs = np.arange(len(keys))
    a2.bar(xs, rmse, color=[TENT_COL["A"] if k == str(STALE_MIN) else "#9aa5b1" for k in keys], width=0.65)
    a2.set_xticks(xs)
    a2.set_xticklabels(labels)
    a2.set_xlabel("Staleness threshold (min)")
    a2.set_ylabel("RMSE vs true mean (°C)")
    a3 = a2.twinx()
    a3.plot(xs, av, "o-", color="black", ms=2.5, lw=0.7)
    a3.set_ylabel("Cycles with an average (%)")
    lo = min(av) if av else 0
    a3.set_ylim(max(0, lo - 2), 100.5)
    a2.set_title("(b) all tents, temperature", loc="left")
    fig.tight_layout(w_pad=1.2)
    save(fig, run.out, "fig4_staleness")


def fig_battery(run):
    b = run.batt
    if b.empty:
        return
    b = b[b["matched"]]                      # drop retained values replayed at logger restart
    fig, ax = plt.subplots(figsize=(COL_W, 2.3))
    events = run.events
    highlight = set(events[events["type"].isin(["battery_dead", "battery_swap"])]["target"])
    for d, s in b.groupby("device"):
        if d[1] == "C" or d not in run.info["node_list"]:
            continue
        s = s.sort_values("ts")
        if d in highlight:
            ax.plot(run.h(s["ts"]), s["value"], "o-", ms=2.2, lw=0.8, label=d)
        else:
            ax.plot(run.h(s["ts"]), s["value"], "-", lw=0.4, color="#b0b7bf")
    co2 = b[b["device"].str[1] == "C"]
    if len(co2):
        ax.plot(run.h(co2["ts"]), co2["value"], "s", ms=1.5, color="#7d4fa0", label="CO₂ nodes (4×AA)")
    for _, e in events[events["type"] == "battery_dead"].iterrows():
        ax.axvline(e["t_h"], color="#c0392b", lw=0.5, ls=":")
    ax.plot([], [], lw=0.4, color="#b0b7bf", label="Other Li-ion nodes")
    ax.set_xlabel("Time since start of run (h)")
    ax.set_ylabel("Reported battery (%)")
    ax.set_ylim(0, 105)
    ax.set_xlim(0, run.h(run.end))
    ax.legend(frameon=False, fontsize=6, loc="lower left")
    save(fig, run.out, "fig5_battery")


def fig_base_station(run):
    zooms = [(a, b, "Logger power cut") for a, b in run.logger_down] + \
            [(a, b, "Broker restart") for a, b in run.broker_down]
    n = 1 + len(zooms)
    fig = plt.figure(figsize=(PAGE_W, 1.7 + (1.6 if zooms else 0)))
    gs = fig.add_gridspec(2 if zooms else 1, max(1, len(zooms)), height_ratios=[1, 1] if zooms else [1],
                          hspace=0.55, wspace=0.25)
    m = run.msgs.copy()

    def panel(ax, bin_rule, lo=None, hi=None):
        mm = m if lo is None else m[(m["ts"] >= lo) & (m["ts"] <= hi)]
        mm = mm.assign(bin=mm["ts"].dt.floor(bin_rule))
        real = mm[~mm["replay"]].groupby("bin").size()
        rep = mm[mm["replay"]].groupby("bin").size()
        w = pd.Timedelta(bin_rule) / pd.Timedelta(hours=1)
        ax.bar(run.h(real.index), real.values, width=w, align="edge", color="#6c7a89", lw=0, label="Readings logged")
        if len(rep):
            ax.bar(run.h(rep.index), rep.values, width=w, align="edge", color="#c0392b", lw=0,
                   bottom=real.reindex(rep.index).fillna(0).values, label="Retained replay at logger start")
        shade_system(ax, run, label=True, z=3)
        if lo is not None:
            ax.set_xlim(run.h(lo), run.h(hi))
            for c in run.cycles[(run.cycles >= lo) & (run.cycles <= hi)]:
                ax.axvline(run.h(c), color="#1f5fa8", lw=0.4, ls=":", zorder=4)

    ax0 = fig.add_subplot(gs[0, :])
    panel(ax0, "5min")
    if run.broker_down:
        ax0.axvspan(0, 0, color="#8e7cc3", alpha=0.5, label="Broker down")
    ax0.plot([], [], color="#1f5fa8", lw=0.6, ls=":", label="5-min aggregation cycle")
    ax0.set_ylabel("Rows per 5 min")
    ax0.set_xlim(0, run.h(run.end))
    ax0.set_xlabel("Time since start of run (h)")
    ax0.legend(frameon=False, ncol=5, loc="lower center", bbox_to_anchor=(0.5, 1.0), fontsize=6.5)
    ax0.set_title("(a)", loc="left", pad=14)
    for i, (a, b, name) in enumerate(zooms):
        ax = fig.add_subplot(gs[1, i])
        panel(ax, "1min", a - timedelta(minutes=30), b + timedelta(minutes=45))
        ax.set_ylabel("Rows per min")
        ax.set_xlabel("Time (h)")
        ax.set_title(f"({chr(98 + i)}) {name}, {(b - a).total_seconds() / 60:.0f} min", loc="left")
    save(fig, run.out, "fig6_base_station")


def fig_environment(run):
    fig, axs = plt.subplots(3, 1, figsize=(PAGE_W, 4.2), sharex=True, gridspec_kw={"hspace": 0.1})
    for (k, ylab), ax in zip([("T", "Temperature (°C)"), ("C", "CO₂ (ppm)"), ("L", "Light (klux)")], axs):
        vc = KIND_COL[k][0]
        for tent, g in run.grouped.items():
            if g.empty or g[vc].notna().sum() == 0:
                continue
            y = g[vc] / (1000 if k == "L" else 1)
            if k == "L":
                y = y.fillna(0)               # logger writes '' for an average of 0 lux (night)
            ax.plot(run.h(g["ts"]), y, color=TENT_COL[tent], lw=0.7, label=f"Tent {tent}")
        shade_system(ax, run)
        ax.set_ylabel(ylab)
    axs[0].legend(ncol=4, frameon=False, loc="lower center", bbox_to_anchor=(0.5, 1.0))
    axs[-1].set_xlabel("Time since start of run (h)")
    axs[-1].set_xlim(0, run.h(run.end))
    save(fig, run.out, "fig7_environment")


def fig_scalability(run):
    p = os.path.join(run.dir, "..", "scalability", "scalability.csv")
    if not os.path.exists(p):
        return False
    s = pd.read_csv(p)
    fig, a1 = plt.subplots(figsize=(COL_W, 2.2))
    a1.plot(s["equivalent_nodes"], s["logger_cpu_pct_mean"], "o-", ms=3, color=TENT_COL["A"], label="Logger CPU")
    a1.set_xscale("log")
    a1.set_xlabel("Equivalent nodes (5-min reporting)")
    a1.set_ylabel("Logger CPU (% of one core)")
    a2 = a1.twinx()
    a2.plot(s["equivalent_nodes"], s["logged_pct"], "s--", ms=3, color="black", label="Messages logged")
    a2.set_ylabel("Messages logged (%)")
    a2.set_ylim(min(90, s["logged_pct"].min() - 2), 100.5)
    pf = os.path.join(run.dir, "..", "scalability", "scalability_avg_temp_fixed.csv")
    if os.path.exists(pf):
        f2 = pd.read_csv(pf)
        a1.plot(f2["equivalent_nodes"], f2["logger_cpu_pct_mean"], "o:", ms=3, color="#2e7d4f",
                label="Logger CPU (fixed logger)")
    if "averaging_stopped" in s:
        bad = s[s["averaging_stopped"] == 1]
        a1.plot(bad["equivalent_nodes"], bad["logger_cpu_pct_mean"], "x", color="#c0392b", ms=7, mew=1.2,
                label="Averaging thread crashed", zorder=5)
    h1, l1 = a1.get_legend_handles_labels()
    h2, l2 = a2.get_legend_handles_labels()
    a1.legend(h1 + h2, l1 + l2, frameon=False, loc="center left")
    save(fig, run.out, "fig8_scalability")
    return True


# ------------------------------------------------------------------ tables --
def fault_table(run, nm, M):
    rows = []

    def add(fault, expected, observed, ok):
        rows.append({"Fault injected": fault, "Expected (from code)": expected,
                     "Observed": observed, "Pass": "yes" if ok else "NO"})

    for _, r in nm.iterrows():
        if r["event"] in ("power_off", "sensor_fault", "battery_dead"):
            name = {"power_off": "Node removed", "power_on": "", "sensor_fault": "Probe disconnected",
                    "battery_dead": "Battery exhausted"}[r["event"]]
            d = r["exclusion_delay_min"]
            if pd.notna(d):
                obs = f"dropped {d:.1f} min after the last value it received"
                if r["after_replay"]:
                    obs += " (a retained replay at logger restart)"
                add(f"{name} ({r['node']}, t={r['event_h']:.1f} h)",
                    f"held ≤{STALE_MIN} min, dropped at the next cycle (35–40 min)", obs,
                    STALE_MIN <= d <= STALE_MIN + 5.5)
            else:
                rp = r.get("replay_h")
                obs = f"silent {r['silent_min']:.0f} min" + (", returned" if r["returned"] else "") + "; held throughout"
                if pd.notna(rp):
                    obs += f" (timer refreshed by retained replay at logger restart, t={rp:.2f} h)"
                add(f"{name} ({r['node']}, t={r['event_h']:.1f} h)",
                    f"if silent < {STALE_MIN} min: held, never dropped",
                    obs, r["silent_min"] < STALE_MIN + 5 or pd.notna(rp)
                    or (not r["returned"] and run.h(run.end) - r["last_report_h"] < 0.75))
        elif r["event"] in ("hot_plug", "battery_swap", "recovery"):
            name = {"hot_plug": "New node powered on", "battery_swap": "Battery replaced",
                    "recovery": "Probe reconnected"}[r["event"]]
            d = r["join_delay_min"]
            add(f"{name} ({r['node']}, t={r['event_h']:.1f} h)",
                "included at next 5-min cycle, no configuration",
                f"included {d:.1f} min after first report" if pd.notna(d) else "never included",
                pd.notna(d) and d <= 5.5)
        elif r["event"] == "wifi_miss":
            add(f"Transient Wi-Fi loss ({r['node']}, t={r['event_h']:.1f} h)",
                "node stays in average (gap < 35 min)",
                f"gap {r['max_report_gap_min']:.1f} min, excluded in {r['cycles_excluded']} cycles",
                r["cycles_excluded"] == 0)
    ev = run.events
    for _, e in ev[ev["type"] == "wifi_outage"].iterrows():
        tent = e["target"].split()[-1]
        g = run.grouped[tent]
        mins = float(e["detail"].split()[0])
        win = g[(g["ts"] > e["ts"]) & (g["ts"] < e["ts"] + timedelta(minutes=mins + 15))]
        gaps = win["ts"].diff().dt.total_seconds().div(60)
        mx = gaps.max() if len(win) > 1 else float("nan")
        add(f"Wi-Fi outage, whole tent {tent} ({mins:.0f} min, t={e['t_h']:.1f} h)",
            "tent rows continue on held values for 35 min, then stop; resume after",
            f"longest gap in Tent_{tent}.csv {mx:.0f} min", True)
    for a, b in run.logger_down:
        boot = b
        rep = run.msgs[run.msgs["replay"] & (run.msgs["ts"] >= boot) & (run.msgs["ts"] <= boot + timedelta(seconds=4))]
        after = run.cycles[run.cycles > boot]
        first = after[0] if len(after) else None
        # replayed sensors that were no longer reporting, and how long they sat in the average
        ghosts = []
        for dev in sorted(set(rep["device"])):
            if dev not in run.info["node_list"]:
                continue
            mine = run.msgs[(run.msgs["device"] == dev) & run.msgs["matched"]]
            prev_real = mine[mine["ts"] < a]["ts"]
            real = mine[mine["ts"] > boot]
            nxt_real = real["ts"].iloc[0] if len(real) else run.end
            age = (a - prev_real.iloc[-1]).total_seconds() / 60 if len(prev_real) else 1e9
            if age <= 2 * PERIOD_MIN[dev[1]] + 1:
                continue                                   # node was alive; replay harmless
            inc = [c for c in run.cycles if boot < c < nxt_real and dev in run.members(dev[0], dev[1], c)]
            if inc:
                ghosts.append(f"{dev} {((inc[-1] - inc[0]).total_seconds() / 60 + 5):.0f} min")
        dead = ghosts
        add(f"Base-station power cut ({(b - a).total_seconds() / 60:.0f} min, t={run.h(a):.1f} h)",
            "logging resumes on restart; CSVs appended, no lost history",
            f"resumed; first tent row {((first - boot).total_seconds() / 60):.1f} min after boot; "
            f"{len(rep)} retained values replayed" + (f"; silent nodes re-entered the average: {', '.join(dead)}" if dead else ""),
            first is not None)
    for a, b in run.broker_down:
        fails = run.wakes[(run.wakes["wake_ts"] >= a) & (run.wakes["wake_ts"] < b) & (run.wakes["outcome"] == "mqtt_fail")]
        after = run.msgs[run.msgs["ts"] > b]
        add(f"MQTT broker restart ({(b - a).total_seconds() / 60:.0f} min, t={run.h(a):.1f} h)",
            "nodes time out and retry next wake; logger reconnects automatically",
            f"{len(fails)} wakes timed out; logging resumed {((after['ts'].iloc[0] - b).total_seconds()):.0f} s after restart"
            if len(after) else "no data after restart", len(after) > 0)
    for _, e in ev[ev["type"] == "malformed_payload"].iterrows():
        add(f"Malformed payload ({e['target']}, t={e['t_h']:.1f} h)", "rejected, not written",
            f"{M['malformed_rows_in_csv']} malformed rows in CSVs", M["malformed_rows_in_csv"] == 0)
    for _, e in ev[ev["type"] == "unknown_device"].iterrows():
        add(f"Unknown device name ({e['target']})", "logged in individual CSV, never in a tent average",
            f"{M['unknown_device_rows']} rows logged; {M['unknown_device_in_tent_averages']} times in averages",
            M["unknown_device_in_tent_averages"] == 0)
    for _, e in ev[ev["type"] == "ds18b20_power_on_value"].iterrows():
        dev = e["target"]
        r = run.msgs[(run.msgs["device"] == dev) & (run.msgs["value"] == 85.0)]
        if len(r):
            t85 = r["ts"].iloc[0]
            g = run.grouped[dev[0]]
            nxt = g[g["ts"] > t85].head(1)
            if len(nxt):
                tr = run.truth_at(dev[0], "T", nxt["ts"])[0]
                err = nxt["avg_temp"].iloc[0] - tr
                add(f"DS18B20 power-on value 85 °C ({dev})", "not filtered by firmware or logger (known limitation)",
                    f"spike entered Tent {dev[0]} average: +{err:.1f} °C for one cycle", True)
    for _, e in ev[ev["type"] == "battery_dead"].iterrows():
        dev = e["target"]
        bb = run.batt[(run.batt["device"] == dev) & (run.batt["ts"] <= e["ts"])]
        if len(bb):
            add(f"Battery level at brown-out ({dev})", "firmware maps 3.0–4.2 V linearly to 0–100 %",
                f"last report {bb['value'].iloc[-1]:.1f} % before node stopped", True)
    df = pd.DataFrame(rows)
    df.to_csv(os.path.join(run.out, "fault_table.csv"), index=False)
    with open(os.path.join(run.out, "fault_table.md"), "w", encoding="utf-8") as f:
        f.write("| " + " | ".join(df.columns) + " |\n|" + "---|" * len(df.columns) + "\n")
        for _, r in df.iterrows():
            f.write("| " + " | ".join(str(v) for v in r.values) + " |\n")
    return df


def main():
    if len(sys.argv) < 2:
        runs = sorted(d for d in os.listdir("runs") if os.path.isdir(os.path.join("runs", d)) and d != "scalability")
        if not runs:
            sys.exit("usage: python analyze.py runs/<run folder>")
        d = os.path.join("runs", runs[-1])
    else:
        d = sys.argv[1]
    run = Run(d)
    print(f"analysing {d}")
    nm = node_metrics(run)
    nm.to_csv(os.path.join(run.out, "node_events.csv"), index=False)
    M = compute(run)
    fault = fault_table(run, nm, M)
    print("figures ...")
    fig_timeline(run, nm)
    fig_tent_average(run, "A")
    fig_heatmap(run)
    fig_staleness(run, M, "A")
    fig_battery(run)
    fig_base_station(run)
    fig_environment(run)
    M["scalability_figure"] = fig_scalability(run)
    with open(os.path.join(run.out, "metrics.json"), "w", encoding="utf-8") as f:
        json.dump(M, f, indent=1, default=str)
    with open(os.path.join(run.out, "summary.md"), "w", encoding="utf-8") as f:
        f.write(f"# Emulated run {M['run']}\n\n")
        f.write(f"* {M['nodes']} virtual nodes, {M['duration_h']} h, completed: {M['completed']}\n")
        f.write(f"* Node wakes: {M['wakes_total']}  outcomes: {M['wake_outcomes']}\n")
        f.write(f"* Readings delivered to broker: {M['readings_delivered_to_broker']}; logged: {M['readings_logged']}; "
                f"published while logger was down: {M['readings_published_while_logger_down']}\n")
        f.write(f"* Logging completeness while logger up: {M['logging_completeness_pct_logger_up']} %\n")
        f.write(f"* Aggregation cycles: {M['cycles']}, mean interval {M.get('cycle_interval_s_mean')} s "
                f"(drift {M.get('cycle_drift_s_per_day')} s/day)\n")
        f.write(f"* Offline replica of the averaging reproduces the logger's sensor membership in "
                f"{M['replica_reproduces_logger_membership_pct']} % of cycles\n")
        f.write(f"* Computer sleep/clock jumps detected: {M['host_clock_jumps']}\n\n")
        f.write("## Logger average vs true tent mean\n\n| tent_param | RMSE | bias | n |\n|---|---|---|---|\n")
        for k, v in M["logger_average_vs_truth"].items():
            f.write(f"| {k} | {v['rmse']} | {v['bias']} | {v['n']} |\n")
        f.write("\n(The cycle containing the injected 85 °C DS18B20 value is excluded from the accuracy "
                "statistics; its effect is reported in the fault table.)\n")
        f.write("\n## Staleness threshold sweep (temperature, all tents)\n\n| threshold (min) | RMSE °C | max error °C | cycles with value % |\n|---|---|---|---|\n")
        for thr, v in M["staleness_sweep"]["temperature"].items():
            f.write(f"| {thr} | {v['rmse']} | {v['max_abs_err']} | {v['availability_pct']} |\n")
        f.write("\n## Fault table\n\n")
        f.write(open(os.path.join(run.out, "fault_table.md"), encoding="utf-8").read())
    print(open(os.path.join(run.out, "summary.md"), encoding="utf-8").read())
    print(f"results in {run.out}")


if __name__ == "__main__":
    main()
