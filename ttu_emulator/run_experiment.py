"""
Emulated testbed for the TTU greenhouse sensor network.

One command starts everything:
    python run_experiment.py scenarios/three_day.json

  1. an MQTT broker (Mosquitto if installed, otherwise testbed/mini_broker.py)
  2. the ORIGINAL base-station logger, original/avg_temp.py (see testbed/run_logger.py)
  3. N virtual ESP32 nodes (testbed/nodes.py) that publish over MQTT exactly as
     the firmware does, while the fault schedule in the scenario file is applied.

Everything the logger writes goes to  runs/<scenario>_<date>/logger_data/
(the same CSV files the Raspberry Pi produces). The emulator separately records
what really happened (ground truth, every wake of every node, every injected
event) in  runs/<...>/emulator/  so the logger's output can be checked.

Stop early with Ctrl+C; whatever has been recorded is kept.
"""
import argparse
import hashlib
import heapq
import json
import os
import platform
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "testbed"))

import paho.mqtt.client as mqtt                                    # noqa: E402
from environment import Environment                                # noqa: E402
from nodes import VirtualNode, liion_soc_at                         # noqa: E402

BROKER_HOST, BROKER_PORT = "127.0.0.1", 1883     # avg_temp.py connects to localhost:1883


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ------------------------------------------------------------------ helpers --
def port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((BROKER_HOST, port)) == 0


def find_mosquitto(explicit=None):
    cands = [explicit] if explicit else []
    w = shutil.which("mosquitto")
    if w:
        cands.append(w)
    cands += [r"C:\Program Files\mosquitto\mosquitto.exe", r"C:\Program Files (x86)\mosquitto\mosquitto.exe",
              "/opt/homebrew/sbin/mosquitto", "/usr/local/sbin/mosquitto", "/usr/sbin/mosquitto",
              "/opt/homebrew/opt/mosquitto/sbin/mosquitto", "/usr/local/opt/mosquitto/sbin/mosquitto"]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def make_client(client_id):
    try:                                    # paho-mqtt 2.x
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=True)
    except AttributeError:                  # paho-mqtt 1.x
        return mqtt.Client(client_id=client_id, clean_session=True)


def publish_session(client_id, msgs, timeout=4.0):
    """One firmware wake: connect, publish (retain=true), disconnect."""
    c = make_client(client_id)
    ok = threading.Event()
    c.on_connect = lambda *a: ok.set()
    try:
        c.connect(BROKER_HOST, BROKER_PORT, keepalive=15)
        c.loop_start()
        if not ok.wait(timeout):
            raise ConnectionError("no CONNACK")
        infos = [c.publish(t, p, qos=0, retain=True) for t, p in msgs]
        for i in infos:
            i.wait_for_publish(timeout)
        c.disconnect()
        return True
    except Exception:
        return False
    finally:
        try:
            c.loop_stop()
        except Exception:
            pass


class KeepAwake:
    """Best effort: stop the computer sleeping during the run."""
    def __init__(self):
        self.proc = None
        try:
            if sys.platform == "win32":
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
                self.mode = "windows SetThreadExecutionState"
            elif sys.platform == "darwin" and shutil.which("caffeinate"):
                self.proc = subprocess.Popen(["caffeinate", "-ims", "-w", str(os.getpid())])
                self.mode = "macOS caffeinate"
            else:
                self.mode = "none (keep the computer awake manually)"
        except Exception as e:
            self.mode = f"failed ({e})"

    def release(self):
        try:
            if sys.platform == "win32":
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            if self.proc:
                self.proc.terminate()
        except Exception:
            pass


# --------------------------------------------------------------- processes --
class Broker:
    def __init__(self, mode, run_dir, mosquitto_path=None):
        self.run_dir = run_dir
        self.proc = None
        self.managed = True
        self.kind = None
        if port_in_use(BROKER_PORT):
            self.managed = False
            self.kind = "external (already running on port 1883)"
            return
        exe = find_mosquitto(mosquitto_path) if mode in ("auto", "mosquitto") else None
        if mode == "mosquitto" and not exe:
            sys.exit("Mosquitto not found. Install it or use --broker builtin")
        if exe:
            conf = os.path.join(run_dir, "logs", "mosquitto.conf")
            with open(conf, "w") as f:
                f.write("listener 1883 127.0.0.1\nallow_anonymous true\npersistence false\n")
            self.cmd = [exe, "-c", conf]
            self.kind = f"mosquitto ({exe})"
        else:
            self.cmd = [sys.executable, "-u", os.path.join(ROOT, "testbed", "mini_broker.py"), "--port", "1883"]
            self.kind = "builtin mini_broker.py"

    def start(self):
        if not self.managed:
            return
        out = open(os.path.join(self.run_dir, "logs", "broker.log"), "a")
        self.proc = subprocess.Popen(self.cmd, stdout=out, stderr=subprocess.STDOUT)
        for _ in range(50):
            if port_in_use(BROKER_PORT):
                return
            time.sleep(0.1)
        raise RuntimeError("broker did not start; see logs/broker.log")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


class Logger:
    def __init__(self, run_dir, logger_path=None):
        self.logger_path = logger_path or os.path.join(ROOT, "original", "avg_temp.py")
        self.base = os.path.join(run_dir, "logger_data")
        self.out_path = os.path.join(run_dir, "logs", "logger_stdout.log")
        self.proc = None

    def start(self):
        out = open(self.out_path, "a", encoding="utf-8")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen([sys.executable, "-u", os.path.join(ROOT, "testbed", "run_logger.py"),
                                      "--base-dir", self.base, "--logger", self.logger_path], stdout=out, stderr=subprocess.STDOUT, env=env)

    def kill(self):
        """Hard stop, like pulling the Raspberry Pi's power."""
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(5)
        self.proc = None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None


# --------------------------------------------------------------- scenario --
def build_nodes(sc):
    """returns {id: (tent, kind, start_h)} for every node in the scenario"""
    nodes = {}
    for tent, counts in sc["layout"].items():
        for kind in "TCL":
            for i in range(1, counts.get(kind, 0) + 1):
                nodes[f"{tent}{kind}{i}"] = (tent, kind, 0.0)
    for ln in sc.get("late_nodes", []):
        nid = ln["id"]
        nodes[nid] = (nid[0], nid[1], float(ln["start_h"]))
    return nodes


class Recorder:
    def __init__(self, run_dir):
        d = os.path.join(run_dir, "emulator")
        os.makedirs(d, exist_ok=True)
        self.events = open(os.path.join(d, "events.csv"), "w", newline="", encoding="utf-8")
        self.events.write("timestamp,t_h,type,target,detail\n")
        self.wakes = open(os.path.join(d, "wakes.csv"), "w", newline="", encoding="utf-8")
        self.wakes.write("wake_ts,publish_ts,node,wake_count,outcome,payload,battery_payload,"
                         "delivered,soc,v_batt\n")
        self.t0 = None

    def event(self, when, typ, target="", detail=""):
        t_h = (when - self.t0).total_seconds() / 3600
        detail = str(detail).replace(",", ";").replace("\n", " ")
        self.events.write(f"{when:%Y-%m-%d %H:%M:%S},{t_h:.4f},{typ},{target},{detail}\n")
        self.events.flush()

    def wake(self, wake_ts, pub_ts, node, outcome, payload, bpayload, delivered, info):
        p = "" if payload is None else payload.strip()
        b = "" if bpayload is None else bpayload.strip()
        pt = "" if pub_ts is None else f"{pub_ts:%Y-%m-%d %H:%M:%S.%f}"[:-3]
        self.wakes.write(f"{wake_ts:%Y-%m-%d %H:%M:%S.%f}"[:-3] + f",{pt},{node.id},{node.wake_count},"
                         f"{outcome},{p},{b},{int(bool(delivered))},{info.get('soc', '')},"
                         f"{info.get('v_batt', '')}\n")

    def flush(self):
        self.wakes.flush()
        self.events.flush()


# ------------------------------------------------------------------- main --
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenario", help="scenario JSON, e.g. scenarios/three_day.json")
    ap.add_argument("--broker", choices=["auto", "mosquitto", "builtin"], default="auto")
    ap.add_argument("--mosquitto-path", default=None)
    ap.add_argument("--out", default=os.path.join(ROOT, "runs"))
    ap.add_argument("--logger", default=None,
                    help="logger to test (default original/avg_temp.py; e.g. fixes/avg_temp_fixed.py)")
    ap.add_argument("--dry-run", action="store_true",
                    help="play the scenario instantly in virtual time (no broker/logger) to check the schedule")
    a = ap.parse_args()
    DRY = a.dry_run
    vclock = {"now": None}

    def now_():
        return vclock["now"] if DRY else datetime.now()

    with open(a.scenario, encoding="utf-8") as f:
        sc = json.load(f)
    start = datetime.now().replace(microsecond=0)
    run_dir = os.path.join(a.out, f"{'DRYRUN_' if DRY else ''}{sc['name']}_{start:%Y%m%d_%H%M%S}")
    vclock["now"] = start
    os.makedirs(os.path.join(run_dir, "logs"), exist_ok=True)
    shutil.copy(a.scenario, os.path.join(run_dir, "scenario.json"))

    rng = random.Random(sc["seed"])
    p = sc["power"]
    node_defs = build_nodes(sc)

    # ---- environment (ground truth) ----
    log("building ground-truth environment ...")
    env = Environment(sc, start, {nid: (t, k) for nid, (t, k, _) in node_defs.items()})

    # ---- virtual nodes ----
    nodes = {}
    batt_every = sc["firmware"]["battery_every_n_wakes"]
    for nid, (tent, kind, start_h) in sorted(node_defs.items()):
        nd = VirtualNode(nid, tent, kind, env, random.Random(f"{sc['seed']}-{nid}"), p, batt_every[kind])
        ov = sc.get("node_overrides", {}).get(nid, {})
        if kind == "C":
            soc = rng.uniform(0.85, 1.0)
        else:
            soc = rng.uniform(0.80, 0.99)
        if "battery_dies_at_h" in ov:
            cyc_mah, cyc_s = nd.cycle_estimate_mah()
            soc_dead = liion_soc_at(p["brownout_v"] + 0.24 * p["liion_internal_ohm"])
            hours = ov["battery_dies_at_h"] - start_h
            soc = soc_dead + cyc_mah * (hours * 3600 / cyc_s) / p["liion_capacity_mah"]
        nd.initial_soc = soc
        nodes[nid] = nd

    # ---- processes ----
    broker = Broker("builtin" if DRY else a.broker, run_dir, a.mosquitto_path)
    if DRY:
        broker.kind, broker.managed = "none (dry run)", True
    logger = Logger(run_dir, os.path.abspath(a.logger) if a.logger else None)
    rec = Recorder(run_dir)
    rec.t0 = start
    with open(logger.logger_path, "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    info = {
        "scenario": sc["name"], "start": start.isoformat(sep=" "), "duration_h": sc["duration_h"],
        "seed": sc["seed"], "broker": broker.kind, "python": sys.version.split()[0],
        "paho_mqtt": getattr(mqtt, "__version__", None) or __import__("paho.mqtt").mqtt.__version__,
        "platform": platform.platform(), "logger_file": os.path.relpath(logger.logger_path, ROOT),
        "avg_temp_sha256": sha, "nodes": len(nodes),
        "node_list": sorted(nodes), "completed": False,
        "sensor_positions": env.position_params,
        "initial_soc": {k: round(n.initial_soc, 4) for k, n in nodes.items()},
    }
    info_path = os.path.join(run_dir, "run_info.json")

    def save_info():
        with open(info_path, "w", encoding="utf-8") as f:
            json.dump(info, f, indent=1)
    save_info()

    log(f"run folder: {run_dir}")
    log(f"broker: {broker.kind}")
    if not DRY and not broker.managed and any(e["type"] == "broker_restart" for e in sc["events"]):
        log("NOTE: broker is not managed by this script, broker_restart events will be skipped")
    log("writing ground truth files ...")
    env.write_truth(os.path.join(run_dir, "emulator", "truth_tent.csv"),
                    os.path.join(run_dir, "emulator", "truth_sensor.csv"), sc["duration_h"] + 0.5)

    if DRY:
        log("DRY RUN: no broker, no logger, virtual clock - checks the schedule only")
        broker.managed = True
        broker.start = broker.stop = lambda: None
        logger.start = logger.kill = lambda: None
        logger.alive = lambda: True
        awake = type("A", (), {"mode": "n/a", "release": lambda self: None})()
    else:
        awake = KeepAwake()
    log(f"keep-awake: {awake.mode}")
    broker.start()
    rec.event(now_(), "broker_start", "", broker.kind)
    logger.start()
    rec.event(now_(), "logger_start", "", os.path.basename(logger.logger_path))
    if DRY:
        vclock["now"] += timedelta(seconds=3)
    else:
        time.sleep(3)

    # ---- schedule ----
    q, seq = [], 0

    def push(when, kind, payload):
        nonlocal seq
        seq += 1
        heapq.heappush(q, (when, seq, kind, payload))

    t0 = now_()
    rec.t0 = t0
    info["emulation_t0"] = t0.isoformat(sep=" ")
    end = t0 + timedelta(hours=sc["duration_h"])
    for nid, (tent, kind, start_h) in node_defs.items():
        if start_h <= 0:
            # nodes switched on one after another during installation
            when = t0 + timedelta(seconds=rng.uniform(0, sc.get("install_spread_min", 5) * 60))
        else:
            when = t0 + timedelta(hours=start_h)
        push(when, "power_on", {"node": nid, "soc": nodes[nid].initial_soc, "why": "install" if start_h <= 0 else "hot-plug"})
    for ev in sc["events"]:
        push(t0 + timedelta(hours=ev["t_h"]), "event", ev)

    state = {"wifi_down": set(), "broker_down": False}
    stats = {"wakes": 0, "published": 0, "failed": 0}
    next_status = t0

    def apply_event(ev, now):
        typ = ev["type"]
        n = nodes.get(ev.get("node", ""))
        note = ev.get("note", "")
        if typ == "power_off":
            n.power_off()
            rec.event(now, typ, n.id, note)
        elif typ in ("power_on", "battery_swap"):
            was_dead = n.dead
            n.power_on(soc=1.0 if typ == "battery_swap" else None)
            rec.event(now, typ, n.id, note or ("replaced flat battery" if was_dead else ""))
            push(now + timedelta(seconds=rng.uniform(1, 3)), "wake", (n.id, n.gen))
        elif typ == "sensor_fault":
            n.sensor_fault = True
            rec.event(now, typ, n.id, f"{note} (for {ev['duration_h']} h)")
            push(now + timedelta(hours=ev["duration_h"]), "event", {"type": "sensor_ok", "node": n.id})
        elif typ == "sensor_ok":
            n.sensor_fault = False
            rec.event(now, typ, n.id, "sensor reconnected")
        elif typ == "co2_flaky":
            n.co2_fail_prob = ev["fail_prob"]
            rec.event(now, typ, n.id, f"S8 read failure prob {ev['fail_prob']} for {ev['duration_h']} h")
            push(now + timedelta(hours=ev["duration_h"]), "event", {"type": "co2_ok", "node": n.id})
        elif typ == "co2_ok":
            n.co2_fail_prob = 0.0
            rec.event(now, typ, n.id, "S8 reads normal")
        elif typ == "wifi_miss":
            n.wifi_miss = ev["wakes"]
            rec.event(now, typ, n.id, f"next {ev['wakes']} wakes fail to join Wi-Fi. {note}")
        elif typ == "wifi_outage":
            tent = ev["tent"]
            state["wifi_down"].add(tent)
            rec.event(now, typ, f"tent {tent}", f"{ev['duration_min']} min")
            push(now + timedelta(minutes=ev["duration_min"]), "event", {"type": "wifi_restored", "tent": tent})
        elif typ == "wifi_restored":
            state["wifi_down"].discard(ev["tent"])
            rec.event(now, typ, f"tent {ev['tent']}")
        elif typ == "logger_restart":
            logger.kill()
            rec.event(now, "logger_power_cut", "raspberry_pi", f"down {ev['down_min']} min. {note}")
            push(now + timedelta(minutes=ev["down_min"]), "event", {"type": "logger_boot"})
        elif typ == "logger_boot":
            logger.start()
            rec.event(now, "logger_start", "raspberry_pi", "systemd restarts avg_temp.py after boot")
        elif typ == "broker_restart":
            if not broker.managed:
                rec.event(now, "broker_restart_skipped", "broker", "external broker")
                return
            broker.stop()
            state["broker_down"] = True
            rec.event(now, "broker_stop", "broker", f"down {ev['down_min']} min. {note}")
            push(now + timedelta(minutes=ev["down_min"]), "event", {"type": "broker_up"})
        elif typ == "broker_up":
            broker.start()
            state["broker_down"] = False
            rec.event(now, "broker_start", "broker", "retained messages lost (persistence false)")
        elif typ == "malformed_payload":
            ok = True if DRY else publish_session(f"esp32_{ev['node']}", [(nodes[ev["node"]].topic, ev["payload"])])
            rec.event(now, typ, ev["node"], f"payload {ev['payload']!r} delivered={ok}")
        elif typ == "unknown_device":
            topic = f"esp32/esp32_{ev['device']}/{ev['kind']}"
            ok = True if DRY else publish_session(f"esp32_{ev['device']}", [(topic, ev["value"])])
            rec.event(now, typ, ev["device"], f"{topic}={ev['value']} delivered={ok}")
        elif typ == "ds18b20_power_on_value":
            n.pending_85 = True
            rec.event(now, typ, n.id, "next reading is the DS18B20 power-on value 85.00 C")
        else:
            rec.event(now, "unknown_event_type", typ, json.dumps(ev))

    log(f"emulation started: {len(nodes)} virtual nodes, {sc['duration_h']} h, ends {end:%Y-%m-%d %H:%M}")
    log("press Ctrl+C to stop early")
    last_loop = time.time()
    try:
        while q:
            when, _, kind, payload = q[0]
            if when > end:
                break
            # sleep until the next action, watching for the host going to sleep
            while not DRY:
                now = datetime.now()
                wait = (when - now).total_seconds()
                gap = time.time() - last_loop
                if gap > 90:
                    rec.event(now, "host_clock_jump", "computer",
                              f"loop paused {gap:.0f} s (sleep/hibernate?) - data in this window is invalid")
                    log(f"WARNING: computer appears to have slept for {gap:.0f} s")
                last_loop = time.time()
                if now >= next_status:
                    el = (now - t0).total_seconds() / 3600
                    log(f"t={el:6.2f} h  wakes={stats['wakes']} published={stats['published']} "
                        f"failed={stats['failed']} logger={'up' if logger.alive() else 'DOWN'}")
                    rec.flush()
                    save_info()
                    next_status = now + timedelta(minutes=10)
                if wait <= 0:
                    break
                time.sleep(min(wait, 1.0))
            heapq.heappop(q)
            if DRY:
                vclock["now"] = when
            now = now_()
            if kind == "power_on":
                n = nodes[payload["node"]]
                n.power_on(soc=payload["soc"])
                rec.event(now, "power_on", n.id, payload["why"])
                push(now + timedelta(seconds=rng.uniform(1, 3)), "wake", (n.id, n.gen))
            elif kind == "event":
                apply_event(payload, now)
            elif kind == "wake":
                n = nodes[payload[0]]
                if not n.powered or payload[1] != n.gen:
                    continue            # node was switched off / re-powered since
                stats["wakes"] += 1
                outcome, pub_off, msgs, active, sleep_s, winfo = n.wake(
                    now, n.tent in state["wifi_down"], state["broker_down"], sc["background"]["wifi_fail_prob"])
                if outcome == "brownout":
                    rec.wake(now, None, n, outcome, None, None, False, winfo)
                    rec.event(now, "battery_dead", n.id, f"brown-out at {winfo['v_batt']} V; node stops")
                    continue
                if msgs:
                    push(now + timedelta(seconds=pub_off), "publish", (n.id, now, msgs, winfo))
                else:
                    stats["failed"] += 1
                    rec.wake(now, None, n, outcome, None, None, False, winfo)
                push(now + timedelta(seconds=active + sleep_s), "wake", (n.id, n.gen))
            elif kind == "publish":
                nid, wake_ts, msgs, winfo = payload
                n = nodes[nid]
                ok = (not state["broker_down"]) if DRY else publish_session(n.client_id, msgs)
                stats["published" if ok else "failed"] += 1
                reading = msgs[0][1]
                batt = msgs[1][1] if len(msgs) > 1 else None
                rec.wake(wake_ts, now, n, "published" if ok else "publish_error", reading, batt, ok, winfo)
        info["completed"] = True
        log("scheduled duration reached")
    except KeyboardInterrupt:
        log("stopped by user (Ctrl+C) - partial run kept")
    finally:
        info["end"] = now_().isoformat(sep=" ")
        info["stats"] = stats
        rec.event(now_(), "run_end", "", "completed" if info["completed"] else "stopped early")
        rec.flush()
        save_info()
        logger.kill()
        broker.stop()
        awake.release()
        if DRY:
            ev = open(os.path.join(run_dir, "emulator", "events.csv"), encoding="utf-8").read().splitlines()
            log("dry-run timeline (install events omitted):")
            for line in ev[1:]:
                if ",power_on," in line and line.endswith("install"):
                    continue
                f = line.split(",")
                print(f"   t={float(f[1]):7.2f} h  {f[2]:<24} {f[3]:<14} {','.join(f[4:])}")
            log(f"wake outcomes: {stats}")
        else:
            log(f"done. Analyse with:\n    python analyze.py \"{run_dir}\"")


if __name__ == "__main__":
    main()
