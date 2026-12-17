# Pod #1 lid guard: every decision the Pico makes about the lid.
#
# This file holds no pins and reads no clocks. main.py feeds it the inputs
# and a millisecond time every 10 ms and applies what it returns. The same
# file runs under MicroPython on the Pico 2 and under ordinary Python on a
# laptop, which is how the tests and the simulator exercise the real logic.
#
# The rules (from the electronics plan):
#   * Closing is the default. The lid opens only when the Pi has asked AND
#     the rain sensor is dry AND answering AND wall power is on AND the Pi's
#     heartbeat is fresh AND the lid has been homed AND nothing is latched.
#   * Any one of rain, a silent rain sensor, a power cut, a silent Pi or the
#     manual button closes the lid, and forgets the Pi's request to open:
#     the Pi has to check the weather again and ask again.
#   * The two limit switches are the final word on position.
#   * A jam while closing gets one retry, then the motor stops for good
#     (FAULT) until the Pi sends CLEAR. A jam while opening closes the lid
#     and blocks opening (LOCKOUT) until CLEAR.

try:
    from time import ticks_add, ticks_diff
except ImportError:  # ordinary Python: plain millisecond integers
    def ticks_add(now, delta):
        return now + delta

    def ticks_diff(a, b):
        return a - b


HOMING = "homing"
CLOSED = "closed"
OPENING = "opening"
OPEN = "open"
CLOSING = "closing"
STOPPED = "stopped"
FAULT = "fault"
JOGGING = "jogging"      # bench only: a short, slow nudge from the JOG command

MOVING = (HOMING, OPENING, CLOSING)


def sample_motor_current(read_u16, driving, offset_v, volts_per_amp):
    if not driving:
        return 0.0
    # Sample a burst across multiple 20 kHz PWM cycles. The G2 drives CS low
    # while braking, so use the peak to keep brake samples out of the estimate.
    peak = 0
    for _ in range(64):
        peak = max(peak, read_u16())
    return max(0.0, (peak * 3.3 / 65535 - offset_v) / volts_per_amp)


class Inputs:
    """One reading of everything the guard listens to."""

    def __init__(self):
        self.closed_sw = False   # True = closed limit switch reads "at limit"
        self.open_sw = False     # True = open limit switch reads "at limit"
        self.rain_pin = False    # True = RG-9 OUT says rain
        self.ac_ok = True        # True = wall power present
        self.button = False      # True = manual close button pressed
        self.amps = 0.0          # motor current
        self.count = 0           # encoder count, already signed and zeroed


class Outputs:
    def __init__(self):
        self.duty = 0.0          # 0..1
        self.direction = 0       # +1 open, -1 close, 0 none
        self.awake = False       # driver SLP pin high
        self.zero_count = False  # main.py should zero the encoder now


class RG9Poller:
    """Asks the RG-9 for its status over serial and decides if it's alive.

    A sensor that stops answering counts as rain, because a cut alarm wire
    on its own would read as "dry".
    """

    def __init__(self, cfg, now):
        self.cfg = cfg
        self.level = None        # last rain level, 0 = dry
        self.misses = 0
        self.ever_answered = False
        self.waiting_since = None
        self.next_poll = ticks_add(now, 2000)
        self.sent_mode = False
        self.last_raw = ""
        self.degraded = False
        self.optics_fault = False

    def ok(self):
        return self.ever_answered and self.misses < self.cfg.RG9_MISSES_DEAD

    def wet(self):
        return self.level is not None and self.level > 0

    def status(self):
        if not self.ok():
            return "silent"
        if self.degraded:
            return "degraded"
        return "ok:%d" % self.level

    def tick(self, now):
        """Returns bytes to send to the sensor, or None."""
        cfg = self.cfg
        if self.waiting_since is not None:
            if ticks_diff(now, self.waiting_since) >= cfg.RG9_REPLY_MS:
                self.waiting_since = None
                self.misses += 1
                gap = cfg.RG9_RETRY_MS if self.misses < cfg.RG9_MISSES_DEAD else cfg.RG9_POLL_MS
                self.next_poll = ticks_add(now, gap)
            return None
        if ticks_diff(now, self.next_poll) >= 0:
            self.waiting_since = now
            if not self.sent_mode:
                # 'P' puts the sensor in polling mode (it answers only when
                # asked); 'R' asks for the rain level.
                self.sent_mode = True
                return b"P\nR\n"
            return b"R\n"
        return None

    def feed_line(self, now, line):
        """Handle one line received from the sensor. Returns True if it was a
        status answer."""
        line = line.strip()
        if line:
            self.last_raw = line[:40]
        if line.startswith(";"):
            return False
        fields = line.lower().replace(",", " ").split()
        if not fields:
            return False
        if fields[0] == "reset":
            self.optics_fault = False
            self.degraded = True
        if "lensbad" in fields or "emsat" in fields:
            self.optics_fault = True
            self.degraded = True
        if len(fields) < 2 or fields[0] != "r" or fields[1] not in "01234567" or len(fields[1]) != 1:
            return False
        self.degraded = self.optics_fault or len(fields) > 2
        level = int(fields[1])
        if level > 0 or not self.degraded:
            self.level = level
        self.misses = 0
        self.ever_answered = True
        self.waiting_since = None
        self.next_poll = ticks_add(now, self.cfg.RG9_POLL_MS)
        return True


class LidGuard:

    def __init__(self, cfg, now):
        self.cfg = cfg
        self.counts_per_deg = (cfg.ENCODER_COUNTS_PER_MOTOR_OUTPUT_REV
                               * cfg.LID_GEAR_RATIO / 360.0)
        self.open_counts = int(cfg.OPEN_ANGLE_DEG * self.counts_per_deg)
        self.rg9 = RG9Poller(cfg, now)

        self.state = HOMING
        self.homed = False
        self.want_open = False
        self.fault = ""          # motor stopped for good until CLEAR
        self.lockout = ""        # opening blocked until CLEAR; closing allowed
        self.close_reason = ""   # why the lid last closed on its own
        self.events = []         # lines for main.py to send to the Pi
        self.close_now = False   # the Pi sent CLOSE

        self.pi_last = None      # time of the Pi's last message
        self.ac_bad_since = None
        self.rain_since = None
        self.button_since = None

        self.move_start = now
        self.move_start_count = 0
        self.last_count = 0
        self.last_count_change = now
        self.jam_since = None
        self.close_retries = 0
        self.retry_at = None
        self.pause_until = None  # motor held off before a direction change
        self.duty = 0.0
        self.direction = 0
        self.homing_attempts = 0
        self._begin_move(HOMING, now, 0)

    # ------------------------------------------------------------ helpers --
    def _event(self, text):
        self.events.append(text)
        if len(self.events) > 20:
            self.events.pop(0)

    def _begin_move(self, state, now, count):
        if self.direction != 0 and self.duty > 0:
            # Changing direction or restarting: let the motor stop first.
            self.pause_until = ticks_add(now, self.cfg.REVERSE_PAUSE_MS)
        self.state = state
        self.move_start = now
        self.move_start_count = count
        self.last_count = count
        self.last_count_change = now
        self.jam_since = None
        self.retry_at = None
        self.far_switch_free = False   # the switch we're moving away from has let go
        self.duty = 0.0
        self.direction = 0

    def _stop(self, state):
        self.state = state
        self.duty = 0.0
        self.direction = 0

    def _set_fault(self, text):
        self._stop(FAULT)
        self.want_open = False
        if not self.fault:
            self.fault = text
            self._event("FAULT " + text)

    def _set_lockout(self, text):
        self.want_open = False
        if not self.lockout:
            self.lockout = text
            self._event("LOCKOUT " + text)

    def pi_alive(self, now):
        return (self.pi_last is not None
                and ticks_diff(now, self.pi_last) < self.cfg.HEARTBEAT_TIMEOUT_MS)

    def angle(self, count):
        if not self.homed:
            return None
        return count / self.counts_per_deg

    # --------------------------------------------------- safety reasons --
    def close_reasons(self, now, inp):
        """Everything that is forcing the lid closed right now."""
        cfg = self.cfg
        reasons = []

        if inp.rain_pin:
            if self.rain_since is None:
                self.rain_since = now
        else:
            self.rain_since = None
        if (self.rain_since is not None
                and ticks_diff(now, self.rain_since) >= cfg.RAIN_DEBOUNCE_MS) or self.rg9.wet():
            reasons.append("rain")
        if not self.rg9.ok():
            reasons.append("rain-sensor-silent")

        if not inp.ac_ok:
            if self.ac_bad_since is None:
                self.ac_bad_since = now
        else:
            self.ac_bad_since = None
        if self.ac_bad_since is not None and ticks_diff(now, self.ac_bad_since) >= cfg.AC_DEBOUNCE_MS:
            reasons.append("power-cut")

        if not self.pi_alive(now):
            reasons.append("pi-silent")

        if inp.button:
            if self.button_since is None:
                self.button_since = now
        else:
            self.button_since = None
        if self.button_since is not None and ticks_diff(now, self.button_since) >= cfg.BUTTON_DEBOUNCE_MS:
            reasons.append("button")
        return reasons

    def why_not_open(self, now, reasons):
        if self.fault:
            return "fault: " + self.fault
        if self.lockout:
            return "lockout: " + self.lockout
        if not self.homed:
            return "not homed"
        if self.retry_at is not None or self.state in (HOMING, CLOSING):
            return "lid is still closing"
        if reasons:
            return ",".join(reasons)
        if self.rg9.degraded:
            return "rain-sensor-degraded"
        return ""

    # ------------------------------------------------------- Pi commands --
    def command(self, now, line):
        """Handle one line from the Pi. Returns the reply line."""
        self.pi_last = now
        parts = line.strip().split()
        if not parts:
            return None
        cmd = parts[0].upper()
        if cmd == "HB":
            return None
        if cmd == "OPEN":
            why = self.why_not_open(now, self._last_reasons)
            if why:
                return "ERR OPEN refused: " + why
            self.want_open = True
            return "ACK OPEN"
        if cmd == "CLOSE":
            self.want_open = False
            self.close_now = True     # also moves a lid left STOPPED
            return "ACK CLOSE"
        if cmd == "STOP":
            self.want_open = False
            if self.state in MOVING or self.state in (OPEN, JOGGING):
                if self.direction != 0 and self.duty > 0:
                    self.pause_until = ticks_add(now, self.cfg.REVERSE_PAUSE_MS)
                self._stop(FAULT if self.fault else STOPPED)
                self._event("stopped by Pi")
            return "ACK STOP"
        if cmd in ("CLEAR", "HOME"):
            self.fault = ""
            self.lockout = ""
            self.close_retries = 0
            self.retry_at = None
            self.want_open = False
            self.homed = False
            self.homing_attempts = 0
            self._begin_move(HOMING, now, self.last_count)
            self._event("cleared, homing")
            return "ACK " + cmd
        if cmd == "JOG":
            # Bench only: run the motor slowly for a moment to check its
            # direction and the encoder. The lid's position isn't trusted
            # afterwards, so it has to home (CLEAR) before it will open.
            try:
                way = parts[1].upper()
                ms = int(parts[2])
            except (IndexError, ValueError):
                return "ERR JOG needs OPEN or CLOSE and milliseconds"
            if way not in ("OPEN", "CLOSE") or ms <= 0 or ms > 2000:
                return "ERR JOG out of range (OPEN or CLOSE, 1 to 2000 ms)"
            if self.state not in (CLOSED, STOPPED, FAULT):
                return "ERR JOG only while the lid is still"
            if way == "OPEN":
                if self._last_reasons:
                    return "ERR JOG OPEN refused: " + ",".join(self._last_reasons)
                if self.rg9.degraded:
                    return "ERR JOG OPEN refused: rain-sensor-degraded"
            self.want_open = False
            self.homed = False
            self.jog_dir = 1 if way == "OPEN" else -1
            self.jog_start = now
            self.jog_ms = ms
            self.jog_start_count = None
            self.state = JOGGING
            return "ACK JOG %s %d" % (way, ms)
        if cmd == "PRESS":
            # The servo is driven by main.py; the guard only validates.
            try:
                ms = int(parts[1])
            except (IndexError, ValueError):
                return "ERR PRESS needs milliseconds"
            if ms <= 0 or ms > self.cfg.SERVO_MAX_PRESS_MS:
                return "ERR PRESS out of range"
            return "ACK PRESS %d" % ms
        return "ERR unknown command " + cmd

    _last_reasons = ()

    # -------------------------------------------------------------- tick --
    def tick(self, now, inp):
        out = Outputs()
        count = inp.count

        if (self.state not in MOVING and self.pause_until is not None
                and ticks_diff(now, self.pause_until) >= 0):
            self.pause_until = None

        reasons = self.close_reasons(now, inp)
        self._last_reasons = reasons

        # Both switches can't be pressed at once: a wire is broken or the
        # switches are swapped. Stop everything.
        if inp.closed_sw and inp.open_sw:
            if self.state != FAULT:
                self._set_fault("both limit switches read pressed (check wiring)")

        # Any safety reason forgets the Pi's request and closes the lid.
        if reasons:
            if self.want_open:
                self.want_open = False
            # A lid stopped by a closing jam keeps its retry delay: the
            # retry below restarts the close when it's due.
            restart = self.state in (OPEN, OPENING) or (
                self.state == STOPPED and self.retry_at is None)
            if restart:
                self.close_reason = reasons[0]
                self._event("closing: " + ",".join(reasons))
                self._begin_move(CLOSING, now, count)

        # Degraded readings inhibit opening without requesting a close.
        if self.rg9.degraded and self.state in (CLOSED, STOPPED, OPENING):
            self.want_open = False
            if self.state == OPENING:
                self._stop(STOPPED)

        # The Pi changed its mind.
        if self.state == OPENING and not self.want_open and not reasons:
            self.close_reason = "pi"
            self._begin_move(CLOSING, now, count)
        if self.state == OPEN and not self.want_open and not reasons:
            self.close_reason = "pi"
            self._begin_move(CLOSING, now, count)
        if self.state == STOPPED and self.want_open:
            self._begin_move(OPENING, now, count)
        if self.close_now:
            self.close_now = False
            if self.state == JOGGING and self.fault:
                self._stop(FAULT)
            elif self.state in (STOPPED, JOGGING) and self.retry_at is None:
                self.close_reason = "pi"
                self._begin_move(CLOSING, now, count)

        if (self.state == CLOSED and self.want_open and not reasons
                and not self.lockout and not self.fault and self.homed):
            self._begin_move(OPENING, now, count)

        # A closing jam waits, then retries once.
        if self.retry_at is not None and self.state == STOPPED:
            if ticks_diff(now, self.retry_at) >= 0:
                self.retry_at = None
                self._event("retrying close")
                self._begin_move(CLOSING, now, count)

        if self.state in MOVING:
            self._drive(now, inp, out)
        elif self.state == JOGGING:
            self._jog(now, inp)

        out.duty = self.duty
        out.direction = self.direction
        out.awake = self.state != FAULT
        if self.state in (CLOSED,) and self.homed and inp.closed_sw and count != 0:
            out.zero_count = True
        if out.zero_count:
            self.last_count = 0

        out_dir = self.direction
        if out_dir == 0:
            out.duty = 0.0
        return out

    # ------------------------------------------------------------ motion --
    def _drive(self, now, inp, out):
        cfg = self.cfg
        count = inp.count
        opening = self.state == OPENING
        target_sw = inp.open_sw if opening else inp.closed_sw

        # Arrived?
        if target_sw:
            if opening:
                self._stop(OPEN)
                self._event("open at %d counts" % count)
            else:
                was_homing = self.state == HOMING
                self._stop(CLOSED)
                self.homed = True
                self.close_retries = 0
                self.homing_attempts = 0
                out.zero_count = True
                self._event("homed" if was_homing else "closed")
            return

        # Driving into the switch at the other end means the motor runs
        # backwards (DIR wired or set the wrong way round).
        far_sw = inp.closed_sw if opening else inp.open_sw
        if not far_sw:
            self.far_switch_free = True
        elif self.far_switch_free:
            self._set_fault("lid hit the %s switch while %s (flip OPEN_DIR_PIN_HIGH)"
                            % ("closed" if opening else "open", self.state))
            return

        # Waiting for the motor to stop before a direction change.
        if self.pause_until is not None:
            if ticks_diff(now, self.pause_until) < 0:
                self.duty = 0.0
                self.direction = 0
                return
            self.pause_until = None
            self.move_start = now
            self.last_count_change = now

        elapsed = ticks_diff(now, self.move_start)

        # Too long?
        limit = cfg.HOME_TIMEOUT_MS if self.state == HOMING else cfg.MOVE_TIMEOUT_MS
        if elapsed > limit:
            self._jammed(now, count, "took longer than %d s" % (limit // 1000))
            return

        # Gone too far without the switch?
        if self.homed:
            over = int(cfg.OVERSHOOT_DEG * self.counts_per_deg)
            if opening and count > self.open_counts + over:
                self._set_lockout("open switch not seen")
                self.close_reason = "open-switch-missed"
                self._begin_move(CLOSING, now, count)
                return
            if self.state == CLOSING and count < -over:
                self._set_fault("closed switch not seen")
                return

        # Encoder going the wrong way?
        moved = count - self.move_start_count
        wrong = -moved if opening else moved
        if elapsed > cfg.START_GRACE_MS and wrong > cfg.WRONG_WAY_COUNTS:
            self._set_fault("encoder counts the wrong way (flip ENCODER_SIGN or OPEN_DIR_PIN_HIGH)")
            return

        # Jam by current, or by a motor that isn't turning.
        if count != self.last_count:
            self.last_count = count
            self.last_count_change = now
        if elapsed > cfg.START_GRACE_MS:
            if inp.amps > cfg.JAM_AMPS:
                if self.jam_since is None:
                    self.jam_since = now
                elif ticks_diff(now, self.jam_since) >= cfg.JAM_MS:
                    self._jammed(now, count, "current %.1f A" % inp.amps)
                    return
            else:
                self.jam_since = None
            if ticks_diff(now, self.last_count_change) >= cfg.STALL_MS:
                self._jammed(now, count, "motor not turning")
                return

        # Speed: ramp up, then slow down near the end.
        if self.state == HOMING or not self.homed:
            top = cfg.HOME_DUTY
        else:
            top = cfg.MAX_DUTY
            near = int(cfg.APPROACH_DEG * self.counts_per_deg)
            if opening and count > self.open_counts - near:
                top = cfg.APPROACH_DUTY
            if not opening and count < near:
                top = cfg.APPROACH_DUTY
        ramp = elapsed / cfg.RAMP_MS if cfg.RAMP_MS > 0 else 1.0
        if ramp > 1.0:
            ramp = 1.0
        duty = top * ramp
        if duty < 0.04:
            duty = 0.04 if top >= 0.04 else top
        self.duty = duty
        self.direction = 1 if opening else -1

    def _jog(self, now, inp):
        if self.jog_start_count is None:
            self.jog_start_count = inp.count
        at_switch = inp.open_sw if self.jog_dir > 0 else inp.closed_sw
        why = ""
        if at_switch:
            why = "switch pressed"
        elif inp.amps > self.cfg.JAM_AMPS:
            why = "current %.1f A" % inp.amps
        elif self.jog_dir > 0 and self._last_reasons:
            why = ",".join(self._last_reasons)
        elif self.jog_dir > 0 and self.rg9.degraded:
            why = "rain-sensor-degraded"
        if why or ticks_diff(now, self.jog_start) >= self.jog_ms:
            self._event("jog %s: %+d counts%s" % (
                "open" if self.jog_dir > 0 else "close", inp.count - self.jog_start_count,
                (", stopped by " + why) if why else ""))
            self._stop(FAULT if self.fault else STOPPED)
            return
        self.duty = self.cfg.HOME_DUTY
        self.direction = self.jog_dir

    def _jammed(self, now, count, why):
        if self.state == OPENING:
            self._set_lockout("jam while opening: " + why)
            self.close_reason = "jam"
            self._begin_move(CLOSING, now, count)
        elif self.state == CLOSING and self.close_retries == 0:
            self.close_retries = 1
            self._stop(STOPPED)
            self.retry_at = ticks_add(now, self.cfg.RETRY_DELAY_MS)
            self._event("jam while closing (%s), retrying" % why)
        elif self.state == HOMING and self.homing_attempts == 0:
            self.homing_attempts = 1
            self._event("homing stuck (%s), retrying" % why)
            self._begin_move(HOMING, now, count)
            self.pause_until = ticks_add(now, self.cfg.RETRY_DELAY_MS)
        else:
            what = "homing" if self.state == HOMING else "closing"
            self._set_fault("jam while %s twice: %s" % (what, why))

    # ------------------------------------------------------------ status --
    def status_line(self, now, inp):
        ang = self.angle(inp.count)
        reasons = self._last_reasons
        return ("ST lid=%s homed=%d want=%d angle=%s count=%d amps=%.2f "
                "rain=%d rainpin=%d rg9=%s ac=%d pi=%d btn=%d csw=%d osw=%d "
                "reasons=%s why=%s fault=%s lockout=%s last_close=%s") % (
            self.state, 1 if self.homed else 0, 1 if self.want_open else 0,
            "-" if ang is None else "%.1f" % ang, inp.count, inp.amps,
            1 if "rain" in reasons else 0, 1 if inp.rain_pin else 0,
            self.rg9.status(),
            1 if inp.ac_ok else 0, 1 if self.pi_alive(now) else 0,
            1 if inp.button else 0, 1 if inp.closed_sw else 0, 1 if inp.open_sw else 0,
            ",".join(reasons) or "-",
            _token(self.why_not_open(now, reasons)) or "-",
            _token(self.fault) or "-", _token(self.lockout) or "-",
            self.close_reason or "-")

    def take_events(self):
        ev = self.events
        self.events = []
        return ev


def _token(text):
    """Status values can't hold spaces; the Pi turns underscores back."""
    return text.replace(" ", "_").replace("=", ":")
