"""
Virtual ESP32 sensor nodes.

Each VirtualNode reproduces the behaviour of the firmware in the repository
(esp32_temperature.ino, esp32_co2.ino, esp32_light.ino), step by step:

  wake -> wakeCount++ -> [light: read VEML7700 first] -> WiFi (10 s timeout)
       -> MQTT (5 s timeout) -> read sensor -> publish (retain=true)
       -> every N wakes: read battery ADC and publish -> deep sleep M minutes

Timing, failure paths, payload text formatting (dtostrf/itoa) and the battery
percentage formula are copied from the firmware. Only the physical world
(sensor readings, radio success, battery chemistry) is modelled.
"""
import math
import random

# ---------------------------------------------------------------- firmware --
FIRMWARE = {
    # kind: (topic suffix, sleep minutes from the .ino file)
    "T": ("temperature", 5),    # esp32_temperature.ino  SLEEP_MINUTES 5
    "C": ("co2", 2),            # esp32_co2.ino          SLEEP_MINUTES 2
    "L": ("light", 5),          # esp32_light.ino        SLEEP_MINUTES 5
}
BATT_MIN_V, BATT_MAX_V = 3.0, 4.2       # all three .ino files
ADC_MAX, VREF, DIVIDER = 4095.0, 3.3, 2.0
DEVICE_DISCONNECTED_C = -127.0


def dtostrf(value: float, width: int, prec: int) -> str:
    """Arduino dtostrf(): right-aligned, minimum width, fixed decimals."""
    return f"{value:{width}.{prec}f}"


def firmware_battery_percent(v_batt: float) -> float:
    """readBatteryPercent() from the firmware, including ADC saturation."""
    v_pin = v_batt / DIVIDER
    raw = max(0, min(int(ADC_MAX), int(round(v_pin / VREF * ADC_MAX))))
    voltage = (raw / ADC_MAX) * VREF * DIVIDER
    pct = (voltage - BATT_MIN_V) / (BATT_MAX_V - BATT_MIN_V) * 100.0
    return max(0.0, min(100.0, pct))


# ----------------------------------------------------------------- battery --
# Open-circuit voltage vs state of charge for a Li-ion 18650 cell
LIION_OCV = [(0.00, 3.00), (0.02, 3.30), (0.05, 3.45), (0.10, 3.60), (0.20, 3.70),
             (0.30, 3.75), (0.40, 3.79), (0.50, 3.82), (0.60, 3.87), (0.70, 3.92),
             (0.80, 3.98), (0.90, 4.06), (1.00, 4.18)]
# 4 x AA alkaline pack (CO2 node): per-cell voltage vs state of charge
AA_OCV = [(0.00, 0.90), (0.10, 1.05), (0.30, 1.15), (0.50, 1.22), (0.70, 1.30),
          (0.90, 1.42), (1.00, 1.58)]


def interp(table, x):
    x = max(table[0][0], min(table[-1][0], x))
    for (x0, y0), (x1, y1) in zip(table, table[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return table[-1][1]


def liion_soc_at(v):
    """inverse of LIION_OCV"""
    for (s0, v0), (s1, v1) in zip(LIION_OCV, LIION_OCV[1:]):
        if v <= v1:
            return s0 + (s1 - s0) * (v - v0) / (v1 - v0)
    return 1.0


class Battery:
    def __init__(self, kind, soc, p):
        self.kind = kind                  # 'liion' or 'aa4'
        self.soc = soc
        self.p = p

    @property
    def capacity_mah(self):
        return self.p["liion_capacity_mah"] if self.kind == "liion" else self.p["aa_capacity_mah"]

    def ocv(self):
        return interp(LIION_OCV, self.soc) if self.kind == "liion" else 4 * interp(AA_OCV, self.soc)

    def loaded_voltage(self, current_a):
        r = self.p["liion_internal_ohm"] if self.kind == "liion" else self.p["aa_pack_internal_ohm"]
        return self.ocv() - current_a * r

    def drain(self, mah):
        self.soc = max(0.0, self.soc - mah / self.capacity_mah)


# -------------------------------------------------------------------- node --
class VirtualNode:
    def __init__(self, node_id, tent, kind, env, rng, params, battery_every):
        self.id = node_id
        self.tent = tent
        self.kind = kind
        self.env = env
        self.rng = rng
        self.p = params
        self.topic_suffix, self.sleep_min = FIRMWARE[kind]
        self.client_id = f"esp32_{node_id}"
        self.topic = f"esp32/{self.client_id}/{self.topic_suffix}"
        self.batt_topic = f"esp32/{self.client_id}/battery"
        self.battery_every = battery_every
        # sensor-specific measurement error (constant for this physical sensor)
        if kind == "T":
            self.bias = rng.gauss(0, 0.12)          # DS18B20 unit-to-unit offset
        elif kind == "C":
            self.bias = rng.gauss(0, 10)            # SenseAir S8 offset (ppm)
        else:
            self.bias = rng.gauss(0, 0.01)          # VEML7700 gain error (fraction)
        self.powered = False
        self.dead = False
        self.wake_count = 0                          # RTC_DATA_ATTR, lost on power loss
        self.battery = Battery("aa4" if kind == "C" else "liion", 1.0, params)
        self.sensor_fault = False                    # probe/sensor disconnected
        self.co2_fail_prob = 0.0                     # flaky S8 UART reads
        self.wifi_miss = 0                           # forced consecutive Wi-Fi failures
        self.pending_85 = False                      # DS18B20 power-on-reset value next read
        self.gen = 0                                 # increments at every power-up

    # ---------------------------------------------------------------------
    def power_on(self, soc=None):
        self.powered, self.dead = True, False
        self.gen += 1
        self.wake_count = 0                          # RTC memory cleared by power loss
        if soc is not None:
            self.battery.soc = soc

    def power_off(self):
        self.powered = False

    # ---------------------------------------------------------------------
    def _wifi_time(self):
        return min(6.0, max(0.9, self.rng.lognormvariate(math.log(2.2), 0.35)))

    def wake(self, now, wifi_down, broker_down, wifi_fail_prob):
        """
        Runs one wake cycle that starts at `now` (datetime).
        Returns (outcome, publish_offset_s, messages, active_s, sleep_s, info)
        messages: list of (topic, payload) published at now + publish_offset_s.
        """
        self.wake_count += 1
        active = 0.5                                 # Serial.begin + delay(500)
        msgs = []
        info = {}

        # Battery brown-out: Wi-Fi TX current makes the supply collapse.
        v_load = self.battery.loaded_voltage(0.24)
        info["v_batt"] = round(self.battery.ocv(), 3)
        if self.kind != "C" and v_load < self.p["brownout_v"]:
            self.dead, self.powered = True, False
            return "brownout", None, [], active + 1.5, None, info

        reading = None
        if self.kind == "L":                         # light firmware reads sensor BEFORE Wi-Fi
            active += 0.15
            if self.sensor_fault:
                return self._finish("sensor_fail", None, msgs, active, info)
            reading = self._measure(now)

        # ---- Wi-Fi ----
        if wifi_down or self.wifi_miss > 0 or self.rng.random() < wifi_fail_prob:
            if self.wifi_miss > 0:
                self.wifi_miss -= 1
            active += 10.0 + 0.05                    # connectWiFi(10000) timeout
            return self._finish("wifi_fail", None, msgs, active, info)
        active += self._wifi_time()

        # ---- MQTT ----
        if broker_down:
            active += 5.0 + 0.05                     # connectMQTT(5000) timeout
            return self._finish("mqtt_fail", None, msgs, active, info)
        active += self.rng.uniform(0.02, 0.15)

        # ---- sensor ----
        if self.kind == "T":
            active += 0.75                           # requestTemperatures(), 12-bit
            if self.sensor_fault:
                return self._finish("sensor_fail", None, msgs, active, info)
            if self.pending_85:
                reading, self.pending_85 = 85.0, False
            else:
                reading = self._measure(now)
            msgs.append((self.topic, dtostrf(reading, 4, 2)))
        elif self.kind == "C":
            total, valid = 0, 0
            for _ in range(3):                       # 3 reads, delay(2000) each
                active += 2.05
                if self.sensor_fault or self.rng.random() < self.co2_fail_prob:
                    continue
                total += int(round(self._measure(now)))
                valid += 1
            if valid == 0:
                return self._finish("sensor_fail", None, msgs, active, info)
            msgs.append((self.topic, str(total // valid)))
        else:
            msgs.append((self.topic, dtostrf(reading, 6, 2)))
        publish_at = active

        # ---- battery every N wakes ----
        if self.wake_count % self.battery_every == 0:
            active += 0.1                            # 10 ADC samples, 10 ms apart
            v = self.battery.loaded_voltage(0.12) + self.rng.gauss(0, 0.012)
            pct = firmware_battery_percent(v)
            msgs.append((self.batt_topic, dtostrf(pct, 4, 1)))
            info["batt_pct"] = round(pct, 1)
        return self._finish("published", publish_at, msgs, active, info)

    def _finish(self, outcome, publish_at, msgs, active, info):
        active += 0.5 + 0.02                         # client.loop(); delay(500); sleep entry
        sleep_s = self.sleep_min * 60.0
        # energy used this cycle (active + the deep sleep that follows)
        p = self.p
        if self.kind == "C":
            mah = (p["co2_node_continuous_ma"] * (active + sleep_s)) / 3600.0
        else:
            mah = (p["active_current_ma"] * active + p["sleep_current_ma"] * sleep_s) / 3600.0
        self.battery.drain(mah)
        info["soc"] = round(self.battery.soc, 4)
        return outcome, publish_at, msgs, active, sleep_s, info

    # ---------------------------------------------------------------------
    def _measure(self, now):
        true = self.env.value(self.id, now)
        g = self.rng.gauss
        if self.kind == "T":
            v = true + self.bias + g(0, 0.03)
            return round(v / 0.0625) * 0.0625        # DS18B20 12-bit resolution
        if self.kind == "C":
            return true + self.bias + g(0, 6)
        lux = true * (1 + self.bias + g(0, 0.01)) + g(0.02, 0.02)
        return max(0.0, lux)

    def cycle_estimate_mah(self):
        """expected charge per wake cycle, used to set a target battery life"""
        p = self.p
        # 0.5 boot + 2.34 mean Wi-Fi join + 0.085 MQTT + sensor + 0.52 sleep entry
        active = 4.2 if self.kind == "T" else 3.6
        return (p["active_current_ma"] * active + p["sleep_current_ma"] * self.sleep_min * 60) / 3600.0, \
            active + self.sleep_min * 60
