# Pod #1 lid guard, Raspberry Pi Pico 2 (MicroPython).
#
# Copy config.py, lidguard.py, encoder.py and this main.py to the Pico. It
# runs main.py at power-up. Every 10 ms it reads the pins, lets lidguard.py
# decide, and drives the motor. See ../README.md and ../BENCH_TEST.md.
#
# Pins (from the electronics plan):
#   GP0/GP1  UART0 to the Pi (TX/RX, crossed over)   GP2  motor PWM
#   GP3      motor DIR                                GP4  driver SLP
#   GP6/GP7  encoder A/B                              GP8  closed switch (NC)
#   GP9      open switch (NC)                         GP10 RG-9 OUT (low = rain)
#   GP11     DRC "AC OK"                              GP12 manual close button
#   GP15     servo                                    GP20/GP21 UART1 to RG-9
#   GP26     driver current sense (ADC0)

import time
from machine import Pin, PWM, ADC, UART

import config as cfg
import lidguard
import encoder

LOOP_MS = 10

# ------------------------------------------------------------------ pins --
pwm = PWM(Pin(2))
pwm.freq(20000)
pwm.duty_u16(0)
dir_pin = Pin(3, Pin.OUT, value=0)
slp_pin = Pin(4, Pin.OUT, value=0)       # driver asleep until we're ready
closed_pin = Pin(8, Pin.IN, Pin.PULL_UP)
open_pin = Pin(9, Pin.IN, Pin.PULL_UP)
rain_pin = Pin(10, Pin.IN, Pin.PULL_UP)  # the plan adds an external 10k too
ac_pin = Pin(11, Pin.IN, Pin.PULL_UP)
button_pin = Pin(12, Pin.IN, Pin.PULL_UP)
cs_adc = ADC(Pin(26))
servo = PWM(Pin(15))
servo.freq(50)
led = Pin("LED", Pin.OUT)

pi_uart = UART(0, baudrate=cfg.PI_BAUD, tx=Pin(0), rx=Pin(1))
rg9_uart = UART(1, baudrate=cfg.RG9_BAUD, tx=Pin(20), rx=Pin(21))


def motor_off():
    pwm.duty_u16(0)
    slp_pin.value(0)


def servo_angle(deg):
    # 0.5 ms to 2.5 ms over 0..180 degrees, at 50 Hz (20 ms period).
    us = 500 + deg * 2000 / 180
    servo.duty_u16(int(us * 65535 / 20000))


def servo_relax():
    servo.duty_u16(0)


# --------------------------------------------------- maintenance mode --
# Hold the close button while plugging in: no watchdog, motor asleep, so
# Thonny or mpremote can edit files without the board restarting.
time.sleep_ms(100)
if button_pin.value() == 0:
    held = True
    for _ in range(20):
        time.sleep_ms(100)
        if button_pin.value() != 0:
            held = False
            break
    if held:
        motor_off()
        print("MAINTENANCE MODE: lid guard not running. Reset the Pico to run it.")
        for _ in range(6):
            led.toggle()
            time.sleep_ms(150)
        raise SystemExit

# ------------------------------------------------------------ start-up --
enc = encoder.make(cfg.ENCODER_MODE)
zero_offset = enc.raw()

# Measure the current-sense offset with the driver awake and the motor still.
slp_pin.value(1)
time.sleep_ms(50)
total = 0
for _ in range(64):
    total += cs_adc.read_u16()
    time.sleep_ms(1)
cs_offset_v = total / 64 * 3.3 / 65535

wdt = None
if cfg.USE_WATCHDOG:
    from machine import WDT
    wdt = WDT(timeout=cfg.WATCHDOG_MS)

now = time.ticks_ms()
guard = lidguard.LidGuard(cfg, now)
inp = lidguard.Inputs()
amps_filtered = 0.0
pi_buf = b""
rg9_buf = b""
last_status = now
last_state = None
press_until = None
servo_angle(cfg.SERVO_REST_DEG)
servo_rest_until = time.ticks_add(now, 600)


def send_pi(line):
    pi_uart.write(line.encode() + b"\n")


send_pi("EV lid guard started")


def read_lines(uart, buf):
    lines = []
    n = uart.any()
    if n:
        buf += uart.read(n)
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            lines.append(line.replace(b"\r", b"").decode("utf-8", "ignore"))
        if len(buf) > 200:  # junk with no newline: drop it
            buf = b""
    return lines, buf


# ------------------------------------------------------------ main loop --
while True:
    loop_start = time.ticks_ms()
    now = loop_start
    if wdt:
        wdt.feed()

    # Inputs. NC switches to ground with pull-ups: pressed or a broken wire
    # both read 1, which the guard treats as "at the limit".
    inp.closed_sw = closed_pin.value() == 1
    inp.open_sw = open_pin.value() == 1
    inp.rain_pin = rain_pin.value() == 0
    ac_raw = ac_pin.value()
    inp.ac_ok = (ac_raw == 0) if cfg.AC_OK_READS_LOW else (ac_raw == 1)
    inp.button = button_pin.value() == 0
    v = cs_adc.read_u16() * 3.3 / 65535
    amps = (v - cs_offset_v) / cfg.CURRENT_SENSE_V_PER_A
    if amps < 0:
        amps = 0.0
    amps_filtered = amps_filtered * 0.7 + amps * 0.3
    inp.amps = amps_filtered
    inp.count = cfg.ENCODER_SIGN * (enc.raw() - zero_offset)

    # Messages from the Pi.
    lines, pi_buf = read_lines(pi_uart, pi_buf)
    for line in lines:
        reply = guard.command(now, line)
        if reply:
            send_pi(reply)
            if reply.startswith("ACK PRESS"):
                ms = int(reply.split()[2])
                servo_angle(cfg.SERVO_PRESS_DEG)
                press_until = time.ticks_add(now, ms)
                servo_rest_until = None

    # Rain sensor serial.
    out_bytes = guard.rg9.tick(now)
    if out_bytes:
        rg9_uart.write(out_bytes)
    lines, rg9_buf = read_lines(rg9_uart, rg9_buf)
    for line in lines:
        if not guard.rg9.feed_line(now, line) and line.strip():
            send_pi("EV rg9 said: " + line.strip()[:40])

    # Decide.
    out = guard.tick(now, inp)
    if out.zero_count:
        zero_offset = enc.raw()

    # Motor.
    if not out.awake:
        motor_off()
    else:
        slp_pin.value(1)
        if out.direction == 0:
            pwm.duty_u16(0)
        else:
            opening = out.direction > 0
            dir_pin.value(1 if opening == cfg.OPEN_DIR_PIN_HIGH else 0)
            pwm.duty_u16(int(out.duty * 65535))

    # Servo: press, then return to rest, then stop holding it.
    if press_until is not None and time.ticks_diff(now, press_until) >= 0:
        press_until = None
        servo_angle(cfg.SERVO_REST_DEG)
        servo_rest_until = time.ticks_add(now, 600)
        send_pi("EV press done")
    if servo_rest_until is not None and time.ticks_diff(now, servo_rest_until) >= 0:
        servo_rest_until = None
        servo_relax()

    # Report.
    for ev in guard.take_events():
        send_pi("EV " + ev)
    if guard.state != last_state or time.ticks_diff(now, last_status) >= cfg.STATUS_EVERY_MS:
        last_state = guard.state
        last_status = now
        send_pi(guard.status_line(now, inp))
        led.toggle()

    spent = time.ticks_diff(time.ticks_ms(), loop_start)
    if spent < LOOP_MS:
        time.sleep_ms(LOOP_MS - spent)
