"""The Pi's own pins: relays, rain and battery-low inputs, SHT45, LED strip.

RealHardware runs on the Pi. SimHardware stands in for it on a laptop and
in the tests; the simulator page can change its readings.
"""

import os
import socket
import subprocess
import time

SHT45_ADDR = 0x44
I2C_SLAVE = 0x0703


def sht_crc(data):
    """Sensirion CRC-8 (polynomial 0x31, start 0xFF)."""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def sht_decode(raw):
    """6 bytes from the SHT45 -> (temp C, RH %), or None if the CRC fails."""
    if len(raw) != 6 or sht_crc(raw[0:2]) != raw[2] or sht_crc(raw[3:5]) != raw[5]:
        return None
    t_raw = raw[0] << 8 | raw[1]
    rh_raw = raw[3] << 8 | raw[4]
    temp = -45 + 175 * t_raw / 65535
    rh = min(100.0, max(0.0, -6 + 125 * rh_raw / 65535))
    return round(temp, 2), round(rh, 1)


def dew_point_c(temp_c, rh):
    import math
    a, b = 17.62, 243.12
    rh = max(rh, 0.1)
    gamma = math.log(rh / 100.0) + a * temp_c / (b + temp_c)
    return b * gamma / (a - gamma)


def tcp_reachable(host, port, timeout=2.0):
    if not host:
        return None
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class SimHardware:
    def __init__(self, n_leds=60):
        self.relays = {"seestar": False, "fan": False, "spare": False}
        self.rain = False
        self.battery_low = False
        self.inside = (18.0, 55.0)
        self.leds = [(0, 0, 0)] * n_leds
        self.seestar_on = True
        self.shutdown_requested = False

    def set_relay(self, name, on):
        self.relays[name] = bool(on)

    def read_rain(self):
        return self.rain

    def read_battery_low(self):
        return self.battery_low

    def read_inside(self):
        return self.inside

    def show(self, frame_rgb):
        self.leds = list(frame_rgb)

    def seestar_reachable(self, host, port):
        return self.seestar_on

    def shutdown(self):
        self.shutdown_requested = True


class RealHardware:
    def __init__(self, cfg):
        from gpiozero import DigitalInputDevice, OutputDevice
        pins = cfg["pins"]
        self.cfg = cfg
        self._relays = {
            "seestar": OutputDevice(pins["relay_seestar"], active_high=True, initial_value=False),
            "fan": OutputDevice(pins["relay_fan"], active_high=True, initial_value=False),
            "spare": OutputDevice(pins["relay_spare"], active_high=True, initial_value=False),
        }
        self.relays = {k: False for k in self._relays}
        # RG-9 OUT is pulled up on the Pico side and goes low for rain.
        self._rain = DigitalInputDevice(pins["rain"], pull_up=True)
        self._batt = DigitalInputDevice(pins["battery_low"], pull_up=True)
        self._i2c_fd = None
        self.inside_error = ""
        self._strip = None
        self.led_error = ""
        self._init_leds(cfg["leds"])

    def _init_leds(self, lcfg):
        try:
            from rpi_ws281x import PixelStrip, ws
            strip_type = getattr(ws, "WS2811_STRIP_" + lcfg["order"], ws.WS2811_STRIP_GRB)
            # 800 kHz, DMA 10, not inverted, full hardware brightness (we
            # scale in software), channel 0 for GPIO18.
            self._strip = PixelStrip(lcfg["count"], lcfg["gpio"], 800000, 10, False, 255, 0, strip_type)
            self._strip.begin()
        except Exception as exc:  # not root, library missing, audio not off
            self._strip = None
            self.led_error = str(exc)[:120]

    def set_relay(self, name, on):
        dev = self._relays[name]
        if on:
            dev.on()
        else:
            dev.off()
        self.relays[name] = bool(on)

    # gpiozero flips .value for pull_up=True inputs (a grounded pin reads 1),
    # so read the raw electrical level from the pin itself: 0 means low.
    def read_rain(self):
        return self._rain.pin.state == 0

    def read_battery_low(self):
        level = self._batt.pin.state
        return level == 0 if self.cfg["battery_low_reads_low"] else level == 1

    def read_inside(self):
        try:
            import fcntl
            if self._i2c_fd is None:
                self._i2c_fd = os.open("/dev/i2c-1", os.O_RDWR)
                fcntl.ioctl(self._i2c_fd, I2C_SLAVE, SHT45_ADDR)
            os.write(self._i2c_fd, bytes([0xFD]))   # measure, high precision
            time.sleep(0.012)
            result = sht_decode(os.read(self._i2c_fd, 6))
            self.inside_error = "" if result else "SHT45 checksum failed"
            return result
        except OSError as exc:
            self.inside_error = str(exc)[:120]
            if self._i2c_fd is not None:
                os.close(self._i2c_fd)
                self._i2c_fd = None
            return None

    def show(self, frame_rgb):
        if self._strip is None:
            return
        from rpi_ws281x import Color
        for i, (r, g, b) in enumerate(frame_rgb[: self._strip.numPixels()]):
            self._strip.setPixelColor(i, Color(r, g, b))
        self._strip.show()

    def seestar_reachable(self, host, port):
        return tcp_reachable(host, port)

    def shutdown(self):
        subprocess.Popen(["/sbin/shutdown", "-h", "now"])
