"""
Synthetic greenhouse-tent environment (the "ground truth").

Produces, at 1-minute resolution for the whole run, the true value seen at
every sensor position and the true spatial mean of each tent. Virtual nodes
sample these values and add sensor-specific error; the analysis compares the
logger's averages against the true tent means.

Everything is driven by a seeded random generator, so a scenario with the same
seed always produces the same environment. The model is intentionally simple
and every parameter is in the scenario file:

  * Sunlight   - half-sine day between sunrise and sunset, per-day sky type
                 (clear / partly_cloudy / overcast) with moving cloud patches.
  * Air temp   - daily min/max cycle (peak mid-afternoon), plus solar heating
                 inside the polyethylene tent (lagged ~20 min) and night-time
                 heat retention. Each sensor position has its own offset and
                 its own exposure to sun (spatial gradient).
  * CO2        - builds up at night (respiration, closed tent) and is drawn
                 down in daylight (photosynthesis), with a first-order lag.
"""
from datetime import datetime, timedelta

import numpy as np

SKY = {
    # (daily mean transmission, cloud-patch depth, noise level)
    "clear": (0.97, 0.03, 0.01),
    "partly_cloudy": (0.75, 0.55, 0.05),
    "overcast": (0.28, 0.10, 0.04),
}


def _ar1(rng, n, phi, sigma):
    x = np.empty(n)
    x[0] = rng.normal(0, sigma / np.sqrt(1 - phi ** 2))
    e = rng.normal(0, sigma, n)
    for i in range(1, n):
        x[i] = phi * x[i - 1] + e[i]
    return x


def _ema(x, tau_min):
    a = 1.0 / max(tau_min, 1.0)
    y = np.empty_like(x)
    y[0] = x[0]
    for i in range(1, len(x)):
        y[i] = y[i - 1] + a * (x[i] - y[i - 1])
    return y


class Environment:
    def __init__(self, scenario: dict, start: datetime, sensors: dict):
        """
        sensors: {sensor_id: (tent, kind)} for every sensor position that will
                 ever exist in the run (kind = 'T', 'C' or 'L').
        """
        self.start = start
        site = scenario["site"]
        tents = scenario["tents"]
        rng = np.random.default_rng(scenario["seed"])
        hours = scenario["duration_h"] + 2
        n = int(hours * 60) + 1
        self.n = n
        t_min = np.arange(n)
        clock_h = (start.hour + start.minute / 60 + start.second / 3600 + t_min / 60.0)
        hod = clock_h % 24
        day = np.floor(clock_h / 24).astype(int)

        # ---- sunlight ----
        sr, ss = site["sunrise_h"], site["sunset_h"]
        solar = np.clip(np.sin(np.pi * (hod - sr) / (ss - sr)), 0, None)
        solar[(hod < sr) | (hod > ss)] = 0.0
        solar = solar ** 1.3
        skies = scenario["sky_by_day"]
        sky_day = [skies[min(d, len(skies) - 1)] for d in day]
        base = np.array([SKY[s][0] for s in sky_day])
        depth = np.array([SKY[s][1] for s in sky_day])
        noise = np.array([SKY[s][2] for s in sky_day])
        patches = _ar1(rng, n, 0.93, 0.35)
        patch01 = 1 / (1 + np.exp(-3 * patches))                 # 0..1 cloud cover
        trans = base + depth * (0.5 - patch01) * 2 * 0.5 + noise * rng.normal(0, 1, n)
        trans = np.clip(trans, 0.12, 1.0)
        sun = solar * trans                                        # 0..1 effective sun
        outdoor_lux = site["peak_lux_outdoor"] * sun
        tent_lux = outdoor_lux * site["tent_transmittance"]

        # ---- outdoor air temperature ----
        ndays = day.max() + 2
        day_trans = np.array([SKY[skies[min(d, len(skies) - 1)]][0] for d in range(ndays)])
        tmin = site["tmin_c"] + rng.normal(0, 0.6, ndays)
        tmax = tmin + (site["tmax_c"] - site["tmin_c"]) * (0.45 + 0.55 * day_trans) + rng.normal(0, 0.5, ndays)
        # interpolate daily min/max smoothly over time (anchor at noon)
        anchor = np.arange(ndays) * 24 + 12
        tmin_t = np.interp(clock_h, anchor, tmin)
        tmax_t = np.interp(clock_h, anchor, tmax)
        mean, amp = (tmax_t + tmin_t) / 2, (tmax_t - tmin_t) / 2
        ph = 2 * np.pi * (hod - site["tmax_hour"]) / 24
        shape = np.cos(ph) + 0.18 * np.cos(2 * ph)                # sharper afternoon peak
        shape = shape / 1.18
        t_out = mean + amp * shape + _ar1(rng, n, 0.98, 0.04)

        sun_lag = _ema(sun, 20)
        night = 1 - np.clip(solar * 4, 0, 1)

        # ---- CO2 (tent level, before position offsets) ----
        co2_target = (site["co2_ambient_ppm"]
                      + site["co2_night_rise_ppm"] * night
                      - site["co2_day_drawdown_ppm"] * np.clip(sun * 1.5, 0, 1))
        co2_tent_base = _ema(co2_target, site["co2_tau_min"]) + _ar1(rng, n, 0.97, 1.5)

        # ---- per-position truth ----
        self.position = {}
        self.position_params = {}
        for sid, (tent, kind) in sorted(sensors.items()):
            tp = tents[tent]
            if kind == "T":
                off = rng.normal(0, 0.35)
                sunf = rng.uniform(0.8, 1.25)
                v = (t_out + tp["temp_offset_c"] + off
                     + site["greenhouse_gain_c"] * sunf * sun_lag
                     + site["night_retention_c"] * night)
                self.position_params[sid] = {"pos_offset_c": round(off, 3), "sun_factor": round(sunf, 3)}
            elif kind == "C":
                off = rng.normal(0, 8)
                v = co2_tent_base + tp["co2_offset_ppm"] + off
                self.position_params[sid] = {"pos_offset_ppm": round(off, 2)}
            else:
                f = rng.uniform(0.82, 1.05)
                v = tent_lux * f
                self.position_params[sid] = {"shade_factor": round(f, 3)}
            self.position[sid] = v

        self.tent_mean = {}
        for tent in sorted({t for t, _ in sensors.values()}):
            for kind in "TCL":
                ids = [s for s, (t, k) in sensors.items() if t == tent and k == kind]
                if ids:
                    self.tent_mean[(tent, kind)] = np.mean([self.position[s] for s in ids], axis=0)
        self.sun = sun
        self.t_out = t_out
        self.sky_day = sky_day

    # value at an arbitrary moment (linear interpolation between minutes)
    def value(self, sensor_id: str, when: datetime) -> float:
        m = (when - self.start).total_seconds() / 60.0
        m = min(max(m, 0), self.n - 1.001)
        i = int(m)
        f = m - i
        arr = self.position[sensor_id]
        return float(arr[i] * (1 - f) + arr[i + 1] * f)

    def write_truth(self, path_tent: str, path_sensor: str, until_h: float):
        n = min(self.n, int(until_h * 60) + 1)
        ts = [(self.start + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S") for i in range(n)]
        kinds = {"T": "temp_c", "C": "co2_ppm", "L": "light_lux"}
        tents = sorted({t for t, _ in self.tent_mean})
        with open(path_tent, "w", newline="") as f:
            f.write("timestamp,tent,temp_c,co2_ppm,light_lux,outdoor_temp_c,sun_fraction\n")
            for i in range(n):
                for tent in tents:
                    vals = []
                    for k in "TCL":
                        a = self.tent_mean.get((tent, k))
                        vals.append("" if a is None else f"{a[i]:.3f}")
                    f.write(f"{ts[i]},{tent},{','.join(vals)},{self.t_out[i]:.3f},{self.sun[i]:.4f}\n")
        with open(path_sensor, "w", newline="") as f:
            f.write("timestamp,sensor,true_value\n")
            ids = sorted(self.position)
            for i in range(n):
                for s in ids:
                    f.write(f"{ts[i]},{s},{self.position[s][i]:.3f}\n")
