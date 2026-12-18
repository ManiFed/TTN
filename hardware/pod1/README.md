# Pod #1 code: lid guard (Pico 2) and controller (Pi 3B)

This is the code for the first Telescope Net backyard pod: a weatherproof box
with a Seestar S50 inside and a motor-driven hinged lid. It follows the
"Telescope pod electronics plan" (Dec 14, 2026). The older clamshell design in
`hardware/pod/` is left as it was.

Two programs, both Python:

| Where | Folder | Job |
|---|---|---|
| Raspberry Pi Pico 2, MicroPython | `pico/` | The **lid guard**. Owns the motor, the limit switches, the rain sensor and the power-cut signal. Decides on its own to close. Only opens when the Pi asks *and* every safety check passes. |
| Raspberry Pi 3B, Python 3 | `pi/podctl/` | The **controller**. Weather (Open-Meteo), night time, temperature and humidity inside the box, relays, fan, lights, Seestar power, clean shutdown on a flat battery, and the web page. It can only *ask* the lid guard to open. |

The bench test, stage by stage, is in [BENCH_TEST.md](BENCH_TEST.md).

## The safety rules, as coded

The lid guard (`pico/lidguard.py`) keeps the lid closed unless all of these are true:

- the Pi asked to open, and has sent something in the last 60 s;
- the rain sensor's OUT pin is dry **and** its serial port reports dry without degradation;
- wall power is on (the DRC-100A's "AC OK" contact, ignoring blips under 1 s);
- the lid has homed since start-up;
- nothing is latched (no fault, no lockout).

Any of rain, a silent rain sensor (2 missed polls), a power cut, a silent Pi
or the manual close button closes the lid **and forgets the Pi's request to
open**. The Pi has to check the weather again and ask again. In manual mode
that means pressing Open again; in auto mode the Pi waits 10 minutes after
everything is clear before it asks.

A degraded serial reading without rain inhibits opening but does not by
itself close an already-open lid. An optics warning inhibits opening until
the sensor resets and sends a healthy reading.

Motion:

- Homes on every start-up: drives slowly toward closed until the closed switch clicks, then zeroes the encoder.
- Ramps up over 0.5 s and slows for the last 20° of travel.
- The limit switches are the final word. The switches are wired normally closed, so a broken wire reads "at the limit" and stops the motor.
- **Jam:** over 4 A for 0.33 s, or no encoder counts for 0.6 s while driving. A jam while closing waits 2 s and retries once, then stops for good (FAULT) until you press Clear. A jam while opening closes the lid and blocks opening (LOCKOUT) until you press Clear.
- Also stops for: both switches reading pressed (wiring fault), the encoder counting the wrong way, the lid driving into the switch at the other end, 15° past an end without its switch, a move taking over 30 s.
- A 1 s watchdog restarts the Pico if its program ever hangs; it then homes (closes).

The Pi pauses Seestar charging while the lid moves, runs the fan from the
inside temperature, and on a low-battery signal closes the lid and shuts
itself down.

In Auto mode, a missing indoor temperature or humidity reading blocks
opening and closes an open lid, even if the forecast would otherwise let
it stay open. A valid reading lets the normal Auto checks decide whether
to reopen. Manual lid control is unchanged.

## The web page

`http://<pi's address>:8080/` on your home WiFi shows the lid, every safety
input, the weather verdict, the inside of the box, the relays and a log, with
buttons for Open, Close, Stop, Clear, Manual, Auto and NEAF demo. Open is only
a request: if the lid guard says no, the page shows why.

Keep it on your home network. Don't forward the port on your router. Set
`web_pin` in your config to make the buttons ask for a PIN.

For the Net later, `GET /api/status` gives everything as JSON, and
`GET /api/v1/safetymonitor/0/issafe` answers Alpaca-style (`{"Value": true}`
while the pod is open and fit to observe).

## Try it on a laptop first (no hardware)

```
cd hardware/pod1/pi
python3 -m podctl --sim
```

Open http://localhost:8080/. The simulator runs the **real** lid guard code
against a pretend motor and lid. Its panel lets you make it rain, cut the wall
power, unplug the rain sensor, freeze the Pi, hold the close button, flatten
the battery, jam the lid, break a switch wire, and change the clouds, rain
chance, gusts and inside temperature.

## Settings

**Pico:** `pico/config.py`. The ones you will touch on the bench:

| Setting | Bench | With the worm drive |
|---|---|---|
| `LID_GEAR_RATIO` | 1 | 28 |
| `MAX_DUTY` / `APPROACH_DUTY` / `HOME_DUTY` | 0.20 / 0.10 / 0.10 | 0.6 / 0.2 / 0.3 |
| `ENCODER_SIGN` | 1, or -1 if JOG OPEN counts down | same |
| `OPEN_DIR_PIN_HIGH` | True, or False if JOG OPEN turns the wrong way | same |
| `AC_OK_READS_LOW` | True if the AC OK contact is closed while powered | same |
| `ENCODER_MODE` | "pio", or "irq" if the PIO counter misbehaves | same |

**Pi:** copy `pi/config.example.json` to `/home/pi/pod.json` and set your
latitude and longitude (decimal degrees, west negative). Everything else has
a default in `pi/podctl/config.py`, with a comment on each.

## Installing

### Pico 2

1. Hold BOOTSEL, plug the Pico into a computer, and drag the MicroPython `.uf2` for the **Pico 2 (RPI_PICO2)** from micropython.org onto the drive that appears.
2. Copy `config.py`, `lidguard.py`, `encoder.py` and `main.py` from `pico/` onto it with Thonny (File, Save as, Raspberry Pi Pico) or `mpremote cp pico/*.py :`.
3. It runs `main.py` at every power-up.

**Maintenance mode:** hold the manual close button while powering the Pico
for 2 s. The lid guard doesn't start (no watchdog, motor driver asleep), so
Thonny can edit files without the board restarting. Reset it to run again.

### Pi 3B (Raspberry Pi OS Lite, Bookworm)

1. Add to `/boot/firmware/config.txt`, then reboot:
   ```
   dtoverlay=disable-bt
   dtparam=audio=off
   dtparam=watchdog=on
   dtparam=i2c_arm=on
   ```
   Also run `sudo raspi-config`, Interface Options, Serial Port: login shell **No**, serial hardware **Yes**.
2. Packages:
   ```
   sudo apt install python3-serial python3-gpiozero python3-venv git
   python3 -m venv --system-site-packages /home/pi/pod-venv
   sudo /home/pi/pod-venv/bin/pip install rpi_ws281x
   git clone https://github.com/ManiFed/TTN.git /home/pi/TTN
   cp /home/pi/TTN/hardware/pod1/pi/config.example.json /home/pi/pod.json
   ```
3. Run it by hand first: `cd /home/pi/TTN/hardware/pod1/pi && sudo /home/pi/pod-venv/bin/python -m podctl --config /home/pi/pod.json --bench`
4. When the bench test passes: `sudo cp pod.service /etc/systemd/system/ && sudo systemctl enable --now pod`.

Root is needed for the LED strip and the clean shutdown.

## The Pi to Pico link

Plain text lines at 115200 baud on the Pi's GPIO14/15 and the Pico's GP0/GP1,
so `python3 -m podctl monitor` shows the whole conversation.

| Pi sends | Meaning |
|---|---|
| `HB` | heartbeat (every 2 s; silence for 60 s closes the lid) |
| `OPEN` / `CLOSE` / `STOP` | requests. `OPEN` is refused with `ERR OPEN refused: <why>` when it isn't safe |
| `CLEAR` | clear a fault or lockout, then home |
| `PRESS <ms>` | press the Seestar's power button with the servo (100 to 5000 ms) |
| `JOG OPEN <ms>` / `JOG CLOSE <ms>` | bench only: run the motor slowly for up to 2 s. Afterwards the lid must home (CLEAR) before it will open |

The Pico sends `ST key=value ...` twice a second, `EV <text>` for events and
`ACK` or `ERR` for each command.

## Safety on the bench

- **Mains:** the wall cord to the DRC-100A is wired by your uncle, unplugged, with the supply closed in its enclosure before it is ever plugged in. Everything after the supply is low voltage.
- **Fuses:** 10 A on the battery lead, 7.5 A on the motor driver feed, 5 A on each regulator input. Fit them before the first power-up, not later.
- **Service switch:** a toggle in the driver's 12 V feed. Off whenever hands are near the motor, the flag or (later) the lid. The software cannot override it.
- **The motor is strong.** Keep fingers off the spinning shaft and the flag.
- **Current protection:** the software watches drive-phase current peaks and encoder stalls. Verify the 4 A software threshold on the bench and set the independent hardware current limit with the G2's VREF; PWM duty does not set the current limit.

## What was tested, and what wasn't

Tested here, in software only:

- 26 tests of the lid guard's rules against a simulated motor, lid, switches, rain sensor and power (`tests/test_pod1_lidguard.py`): homing, open and close, rain, silent rain sensor, power cut and 1 s blips, silent Pi, close button, "must ask again", jam retry then fault, opening jam lockout, both switches, overshoot, wrong-way encoder or motor, stop then close, JOG, and the worm-drive speeds fitting the time limits.
- 19 tests of the Pi controller (`tests/test_pod1_controller.py`): night and day, the cloud rule's 45 and 20 minute timers, stale forecasts, Open-Meteo parsing, rain chance and gusts, the reopen wait, dew inside, battery shutdown, the Seestar charging pause, the fan, Seestar auto power-on, demo mode, lights, the SHT45 checksum and the web page with a PIN.
- The Pico files compile with `mpy-cross` (MicroPython's compiler), so there are no syntax errors.

Not tested, and only the bench can check:

- The PIO encoder counter and the pins on a real Pico 2.
- The current-sense scale (about 20 mV per amp) and its zero offset.
- The RG-9's serial reply format. The code expects `R 0` / `R 1` style lines; anything else shows on the page as "rg9 said: ...".
- Which way the DRC-100A's AC OK and battery-low contacts read.
- Which way the motor turns for "open" and which way the encoder counts.
- Whether the default 2 s servo press turns the Seestar on reliably (auto power-on is off until you set `seestar.auto_power_on`).
- Whether the Seestar answers on port 4700 for the "is it on?" check.
- The LED strip, relays and SHT45 on the real Pi.
