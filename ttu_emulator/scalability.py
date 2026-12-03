"""
Scalability test of the base-station logger (original avg_temp.py).

    python scalability.py            (about 35 minutes)
    python scalability.py --quick    (about 12 minutes, for a first look)

Runs the original logger against increasing message rates and records how much
CPU and memory it needs and whether every message reaches the CSVs. Each rate is
expressed as the equivalent number of nodes reporting every 5 minutes
(rate x 300 s). A fresh logger is started for every stage.

Results: runs/scalability/scalability.csv  (picked up by analyze.py as fig 8)
Note: here the virtual publishers keep their MQTT connection open (to reach high
rates); the logger's work per message is the same as with real nodes.
Many new device names keep appearing during this test, which exposes a race in
avg_temp.py: log_grouped() iterates the shared `state` dict while the MQTT
thread adds devices; the resulting RuntimeError stops the 5-min averaging for
good. The column `averaging_stopped` records whether this happened.
"""
import argparse
import os
import shutil
import threading
import time
from datetime import datetime

import psutil

import run_experiment as rx

STAGES = [0.2, 1, 5, 20, 50, 100]          # messages per second


def count_rows(base):
    n = 0
    for fn in ("temperature_log.csv", "co2_log.csv", "light_log.csv"):
        p = os.path.join(base, fn)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                n += sum(1 for _ in f) - 1
    return n


def publisher(worker, n_workers, rate, n_dev, stop, sent):
    c = rx.make_client(f"scal_pub_{worker}_{time.time_ns()}")
    ok = threading.Event()
    c.on_connect = lambda *a: ok.set()
    c.connect(rx.BROKER_HOST, rx.BROKER_PORT, 30)
    c.loop_start()
    ok.wait(5)
    my_rate = rate / n_workers
    interval = 1.0 / my_rate
    nxt = time.perf_counter()
    i = worker
    kinds = [("T", "temperature", "{:.2f}", 25.0), ("C", "co2", "{:d}", 450), ("L", "light", "{:6.2f}", 1500.0)]
    while not stop.is_set():
        tent = "ABC"[i % 3]
        k, topic, fmt, base = kinds[(i // 3) % 3]
        dev = f"{tent}{k}{(i // 9) % max(1, n_dev // 9) + 1}"
        val = fmt.format(int(base) if k == "C" else base + (i % 7) * 0.1)
        c.publish(f"esp32/esp32_{dev}/{topic}", val, qos=0, retain=False)
        sent[worker] += 1
        i += n_workers
        nxt += interval
        d = nxt - time.perf_counter()
        if d > 0:
            time.sleep(d)
    time.sleep(0.5)
    c.loop_stop()
    c.disconnect()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--broker", choices=["auto", "mosquitto", "builtin"], default="auto")
    ap.add_argument("--logger", default=None, help="default original/avg_temp.py")
    ap.add_argument("--rates", default=None, help="comma-separated msg/s, e.g. 20,100")
    a = ap.parse_args()
    stages = [float(x) for x in a.rates.split(",")] if a.rates else STAGES
    logger_path = os.path.abspath(a.logger) if a.logger else None
    tag = "" if not a.logger else "_" + os.path.splitext(os.path.basename(a.logger))[0]
    stage_s = 110 if a.quick else 330
    root = os.path.join(rx.ROOT, "runs", "scalability")
    raw = os.path.join(root, datetime.now().strftime("raw_%Y%m%d_%H%M%S") + tag)
    os.makedirs(os.path.join(raw, "logs"), exist_ok=True)
    broker = rx.Broker(a.broker, raw)
    broker.start()
    rx.log(f"broker: {broker.kind}")
    rows = []
    for rate in stages:
        rate = int(rate) if float(rate).is_integer() else rate
        stage_dir = os.path.join(raw, f"rate_{rate}")
        os.makedirs(os.path.join(stage_dir, "logs"), exist_ok=True)
        lg = rx.Logger(stage_dir, logger_path)
        lg.start()
        time.sleep(3)
        proc = psutil.Process(lg.proc.pid)
        proc.cpu_percent(None)
        n_dev = int(rate * 300)
        n_workers = 1 if rate < 5 else 4 if rate < 50 else 8
        stop = threading.Event()
        sent = [0] * n_workers
        th = [threading.Thread(target=publisher, args=(w, n_workers, rate, n_dev, stop, sent), daemon=True)
              for w in range(n_workers)]
        for t in th:
            t.start()
        cpu, rss = [], []
        t_end = time.time() + stage_s
        while time.time() < t_end:
            time.sleep(1)
            try:
                cpu.append(proc.cpu_percent(None))
                rss.append(proc.memory_info().rss / 1e6)
            except psutil.Error:
                break
        stop.set()
        for t in th:
            t.join(5)
        time.sleep(5)
        logged = count_rows(lg.base)
        grouped = 0
        gd = os.path.join(lg.base, "grouped_data")
        for fn in os.listdir(gd) if os.path.isdir(gd) else []:
            with open(os.path.join(gd, fn), encoding="utf-8") as f:
                grouped += sum(1 for _ in f) - 1
        lg.kill()
        with open(lg.out_path, encoding="utf-8", errors="replace") as f:
            out_txt = f.read()
        exceptions = out_txt.count("Traceback")
        expected_rows = 3 * int(stage_s // 300)
        total = sum(sent)
        r = {"rate_msgs_per_s": rate, "equivalent_nodes": n_dev, "stage_s": stage_s, "sent": total,
             "logged": logged, "logged_pct": round(100 * logged / max(1, total), 3),
             "logger_cpu_pct_mean": round(sum(cpu[2:]) / max(1, len(cpu[2:])), 2),
             "logger_cpu_pct_max": round(max(cpu) if cpu else 0, 1),
             "logger_rss_mb_max": round(max(rss) if rss else 0, 1), "grouped_rows": grouped,
             "grouped_rows_expected": expected_rows, "logger_exceptions": exceptions,
             "averaging_stopped": int(exceptions > 0 or grouped < expected_rows)}
        rows.append(r)
        rx.log(f"rate {rate}/s (~{n_dev} nodes): sent {total}, logged {logged} ({r['logged_pct']} %), "
               f"CPU {r['logger_cpu_pct_mean']} %, RSS {r['logger_rss_mb_max']} MB"
               + ("  !! averaging thread crashed (see logs)" if r["averaging_stopped"] else ""))
    broker.stop()
    out = os.path.join(root, f"scalability{tag}.csv")
    with open(out, "w", encoding="utf-8") as f:
        f.write(",".join(rows[0].keys()) + "\n")
        for r in rows:
            f.write(",".join(str(v) for v in r.values()) + "\n")
    shutil.copy(out, os.path.join(raw, "scalability.csv"))
    rx.log(f"saved {out}")


if __name__ == "__main__":
    main()
