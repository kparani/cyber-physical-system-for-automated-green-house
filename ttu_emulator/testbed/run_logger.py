"""
Runs the ORIGINAL base-station logger (original/avg_temp.py) on a laptop.

Exactly two things differ from running it on the Raspberry Pi, and both are
outside the logger's logic:
  1. `smbus2` is replaced by testbed/virtual_rtc.py (virtual DS3231 RTC that
     returns the host clock), because there is no I2C bus on a laptop.
  2. The single line   BASE_DIR = "/home/tent1/tent_data"   is redirected to
     the run's output folder, because that Pi path does not exist here.

The script refuses to run if avg_temp.py does not contain that BASE_DIR line
exactly once, and prints the SHA-256 of the file so the run can be tied to a
specific version of the logger.
"""
import argparse
import hashlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ORIGINAL = os.path.join(ROOT, "original", "avg_temp.py")
PI_LINE = 'BASE_DIR = "/home/tent1/tent_data"'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-dir", required=True, help="folder where the CSVs will be written")
    ap.add_argument("--logger", default=ORIGINAL, help="path to avg_temp.py")
    a = ap.parse_args()

    sys.path.insert(0, HERE)
    import virtual_rtc
    sys.modules["smbus2"] = virtual_rtc

    with open(a.logger, "rb") as f:
        raw = f.read()
    sha = hashlib.sha256(raw).hexdigest()
    src = raw.decode("utf-8")
    if src.count(PI_LINE) != 1:
        sys.exit(f"[run_logger] expected the line {PI_LINE!r} exactly once in {a.logger}")

    base_dir = os.path.abspath(a.base_dir)
    os.makedirs(base_dir, exist_ok=True)
    src = src.replace(PI_LINE, f"BASE_DIR = {base_dir!r}")
    print(f"[run_logger] avg_temp.py sha256={sha}", flush=True)
    print(f"[run_logger] BASE_DIR -> {base_dir}", flush=True)
    print(f"[run_logger] smbus2 -> virtual DS3231 (host clock)", flush=True)

    code = compile(src, a.logger, "exec")
    g = {"__name__": "__main__", "__file__": a.logger}
    try:
        exec(code, g)
    except KeyboardInterrupt:
        pass
    finally:
        # The logger's threading.Timer chain is non-daemon; exit hard so the
        # process actually stops (same effect as pulling the Pi's power).
        sys.stdout.flush()
        os._exit(0)


if __name__ == "__main__":
    main()
