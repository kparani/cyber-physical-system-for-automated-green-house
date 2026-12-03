"""
Virtual DS3231 real-time clock.

The original logger (original/avg_temp.py) imports `smbus2` and reads the
DS3231 RTC over I2C at address 0x68. A laptop has neither the I2C bus nor the
chip, so this module is installed in place of `smbus2` before the logger runs.
It answers the same register read with the host computer's local time, BCD
encoded exactly as the DS3231 does. The logger's own get_rtc_time() code is
therefore executed unchanged.
"""
from datetime import datetime

DS3231_ADDR = 0x68


def _bcd(v: int) -> int:
    return ((v // 10) << 4) | (v % 10)


class SMBus:
    def __init__(self, bus=1):
        self.bus = bus

    def read_i2c_block_data(self, addr, register, length):
        if addr != DS3231_ADDR or register != 0x00:
            raise OSError(f"virtual RTC: no device at 0x{addr:02x} reg 0x{register:02x}")
        n = datetime.now()
        regs = [
            _bcd(n.second),          # 0x00 seconds
            _bcd(n.minute),          # 0x01 minutes
            _bcd(n.hour),            # 0x02 hours (24 h mode)
            _bcd(n.isoweekday()),    # 0x03 day of week
            _bcd(n.day),             # 0x04 date
            _bcd(n.month),           # 0x05 month (century bit 0)
            _bcd(n.year - 2000),     # 0x06 year
        ]
        return regs[:length]

    def close(self):
        pass
