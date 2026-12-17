"""Talking to the Pico lid guard.

The Pi and Pico exchange plain text lines over the serial wire, so a laptop
on the same wire shows the whole conversation:

  Pi -> Pico   HB | OPEN | CLOSE | STOP | CLEAR | HOME | PRESS <ms>
  Pico -> Pi   ST key=value ...   status, twice a second
               EV <text>          something happened
               ACK <cmd> | ERR <text>
"""

import collections
import threading
import time

INT_KEYS = ("homed", "want", "count", "rain", "rainpin", "ac", "pi", "btn", "csw", "osw")
TEXT_KEYS = ("why", "fault", "lockout")
STATUS_KEYS = INT_KEYS + TEXT_KEYS + ("lid", "angle", "amps", "reasons", "rg9", "last_close")


def parse_status(line):
    """Turn an "ST ..." line into a dict, or None if it isn't one."""
    parts = line.strip().split()
    if not parts or parts[0] != "ST":
        return None
    st = {}
    for token in parts[1:]:
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        st[key] = value
    if not all(st.get(key) for key in STATUS_KEYS):
        return None
    try:
        for key in INT_KEYS:
            st[key] = int(st[key])
        st["amps"] = float(st["amps"])
        angle = st["angle"]
        st["angle"] = None if angle == "-" else float(angle)
    except ValueError:
        return None
    reasons = st["reasons"]
    st["reasons"] = [] if reasons == "-" else reasons.split(",")
    for key in TEXT_KEYS + ("last_close",):
        value = st[key]
        st[key] = "" if value == "-" else value.replace("_", " ")
    return st


class PicoLink:
    """Shared bookkeeping for the real serial link and the simulated one."""

    def __init__(self):
        self.status = None
        self.status_time = 0.0
        self.events = collections.deque(maxlen=200)
        self.replies = collections.deque(maxlen=50)
        self.lock = threading.Lock()

    def handle_line(self, line):
        line = line.strip()
        if not line:
            return
        if line.startswith("ST "):
            st = parse_status(line)
            if st is not None:
                with self.lock:
                    self.status = st
                    self.status_time = time.monotonic()
        elif line.startswith("EV "):
            self.events.append((time.time(), line[3:]))
        elif line.startswith(("ACK", "ERR")):
            self.replies.append((time.time(), line))
            if line.startswith("ERR"):
                self.events.append((time.time(), line))
        else:
            self.events.append((time.time(), "pico: " + line[:80]))

    def get_status(self, max_age_s=3.0):
        """Latest status, or None if the Pico has gone quiet."""
        with self.lock:
            if self.status is None or time.monotonic() - self.status_time > max_age_s:
                return None
            return dict(self.status)

    def send(self, line):
        raise NotImplementedError

    def close(self):
        pass


class SerialLink(PicoLink):
    def __init__(self, port, baud):
        super().__init__()
        import serial  # pyserial; apt install python3-serial
        self.ser = serial.Serial(port, baud, timeout=0.2)
        self._stop = False
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    def _reader(self):
        buf = b""
        while not self._stop:
            try:
                chunk = self.ser.read(256)
            except Exception as exc:  # unplugged cable etc.
                self.events.append((time.time(), "serial error: %s" % exc))
                time.sleep(1)
                continue
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self.handle_line(raw.decode("utf-8", "ignore"))
            if len(buf) > 1000:
                buf = b""

    def send(self, line):
        self.ser.write(line.encode() + b"\n")

    def close(self):
        self._stop = True
        self.ser.close()
