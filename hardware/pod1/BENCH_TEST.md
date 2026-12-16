# Pod #1 bench test

Same order as the electronics plan: test each stage before adding the next, so
any problem is easy to find. Each stage says what to run, what you should see,
and what to change if you don't.

Before the visit, on a laptop: `cd hardware/pod1/pi && python3 -m podctl --sim`,
open http://localhost:8080/ and click through the simulator panel once, so the
page looks familiar.

Keep a notebook open. Stages 1, 4, 6 and 8 each produce a fact the code needs
(contact polarity, rain sensor replies, motor and encoder direction, press
length).

## Stage 1. Power (your uncle)

1. With everything unplugged, your uncle wires the 3-prong cord to the DRC-100A's screw terminals and closes the supply in its enclosure.
2. Plug in. Measure **13.8 V** at the output with nothing connected.
3. Connect the battery through the **10 A fuse**. Unplug the wall: the output stays up.
4. Multimeter on continuity across the **AC OK** contact. Note whether it **beeps while the wall is plugged in** (closed) and goes silent when unplugged (open). The code assumes exactly that (`AC_OK_READS_LOW = True` in `pico/config.py`). If it's the other way round, set it to `False`.
5. Do the same for the **battery-low** contact if you can bring the battery down (or just note it's open while the battery is healthy). The Pi assumes closed = low (`"battery_low_reads_low": true`).

## Stage 2. 5 V rails

1. Connect both regulators through their **5 A fuses**.
2. Measure **5.0 to 5.1 V** on each before plugging in any load.

## Stage 3. Controllers and the serial link

1. Add the `config.txt` lines from README.md (including `dtparam=i2c_arm=on`), set the serial port in `raspi-config`, reboot.
2. Power the Pi from rail A (not micro-USB as well). It boots.
3. Solder the Pico's headers. Power it from rail A through the 1N5817 diode. Flash MicroPython and copy the four `pico/` files (README.md, Installing).
4. Wire GP0/GP1 to the Pi's GPIO15/GPIO14, crossed over. Wire the **AC OK** contact to GP11 and the **manual close button** to GP12 now too.
5. On the Pi: `cd /home/pi/TTN/hardware/pod1/pi && python3 -m podctl monitor --config /home/pi/pod.json --all`

You should see `EV lid guard started`, then `ST ...` lines twice a second.
With the motor, switches and rain sensor not wired yet, expect these in the
status, and they are fine for now:

- `reasons=rain-sensor-silent` (no rain sensor yet)
- `fault=both_limit_switches_read_pressed` (unconnected normally-closed switch inputs read "pressed")

Checks:

- `ac=1` while the wall is plugged in. Unplug the wall: within a second, `power-cut` appears in `reasons`. If it's backwards, flip `AC_OK_READS_LOW`.
- Hold the close button: `btn=1` and `button` in `reasons`.
- The monitor sends a heartbeat every 2 s, so `pi=1`. Run it with `--no-heartbeat` instead and after 60 s `pi-silent` appears in `reasons`.

## Stage 4. Rain sensor

1. RG-9 J1 V+ to the **12 V rail** (not its 3.3 V pin), GND to ground. OUT to Pico GP10 with the 10 kΩ pull-up to 3V3, and through 1 kΩ to Pi GPIO23. J2 serial to GP20/GP21.
2. Set its DIP switches: most sensitive, and hold "rain" for 15 minutes after it stops.
3. Monitor again. Within a minute: `rg9=ok:0` (it answered and it's dry), and `rain-sensor-silent` gone from `reasons`.
4. A reply like `R 0 TooCold` reports `rg9=degraded` and blocks opening; it is not a dry reading. Write down any unexpected `EV rg9 said: ...` lines.
5. Mist it with a spray bottle: `rainpin=1`, `rain` in `reasons`, and on the Pi `python3 -m podctl sensors --config /home/pi/pod.json` shows `rain pin: WET`.
6. Unplug the J2 serial wires: after two missed polls (up to about 2 minutes) `rg9=silent` and `rain-sensor-silent` in `reasons`. To make that quicker on the bench, set `RG9_POLL_MS = 10000` in `pico/config.py` and put it back afterwards.

## Stage 5. Relays, sensors and lights

On the Pi:

```
python3 -m podctl relay seestar on --config /home/pi/pod.json      # clicks, Seestar charges
python3 -m podctl relay fan on --config /home/pi/pod.json          # fan spins
python3 -m podctl relay spare on --config /home/pi/pod.json
python3 -m podctl sensors --config /home/pi/pod.json               # SHT45 temperature, humidity
sudo /home/pi/pod-venv/bin/python -m podctl leds demo --config /home/pi/pod.json
sudo /home/pi/pod-venv/bin/python -m podctl leds rain --config /home/pi/pod.json
```

- Note whether the Seestar charges at full speed through relay 1 (its app or a USB meter shows it).
- If the SHT45 says "no reading", check the STEMMA cable and that I2C is on (`ls /dev/i2c-1`).
- If the LEDs don't start, the message says why. Usually: not run with sudo, or `dtparam=audio=off` missing.

## Stage 6. Motor (service switch OFF first)

Bench setup from the plan: a flag taped to the motor shaft, the two limit
switches where the flag hits them. **Keep fingers off the shaft.**

1. Service switch **off**. Wire the G2 driver (PWM GP2, DIR GP3, SLP GP4, CS GP26), the motor through its bullet connectors, the encoder to GP6/GP7, the closed switch to GP8 and the open switch to GP9 (each switch: COM to ground, NC to the pin).
2. Before turning the service switch on: in the monitor, press each switch by hand. `csw` and `osw` should read 1 while pressed and 0 when let go. (The `both limit switches` fault from stage 3 stays until you send `CLEAR`.)
3. Turn the **service switch on**. Send `CLEAR`. The lid guard homes: the flag turns slowly until the closed switch clicks, then `EV homed`.
   - If it turns away from the closed switch, the guard stops with a fault (the encoder counting the wrong way, or the flag reaching the open switch). Fix the direction (next step) and `CLEAR` again.
4. Direction check: `JOG OPEN 300`. The flag should move away from the closed switch, and `EV jog open: +N counts` should be **positive**.
   - Flag moved the wrong way: set `OPEN_DIR_PIN_HIGH = False`.
   - Counts negative: set `ENCODER_SIGN = -1`.
   - Counts 0: check the encoder plug; or try `ENCODER_MODE = "irq"`.
   After any change: copy `config.py` to the Pico, reset, `CLEAR`.
5. `CLEAR` again to home, then in the web page (`sudo /home/pi/pod-venv/bin/python -m podctl --config /home/pi/pod.json --bench`, open `http://<pi>:8080/`) press **Open**, then **Close**. The flag travels between the switches and stops at each.
6. Current sense: the page shows the approximate drive-phase peak current, and 0.00 at rest. Verify the reading against a reference before relying on the cutoff. The G2 nominal scale is 0.020 V/A and `CURRENT_SENSE_OFFSET_V` defaults to 0.050 V. Zero-current calibration requires measuring CS with the motor disconnected and PWM held high, not while braking. Set and verify the G2's independent hardware current limit via VREF.
7. Note the count at `EV open at N counts`. On the bench (gear ratio 1, 150°) that's about 297. Different is fine as long as the switches stop it.

## Stage 7. Safety tests, one at a time

Start each from Open (press Open on the page).

| Test | Do | Expect |
|---|---|---|
| Rain | Mist the rain sensor | Closes. Log: closing: rain. The Open request is dropped; the page asks you to press Open again |
| Power cut | Unplug the wall | Closes on battery within about a second |
| Silent Pi | Stop the Pi program (Ctrl+C) | Pico closes within about 60 s |
| Broken switch wire | Pull the **closed** switch's wire while open | Motor stops with a fault ("both limit switches read pressed"). Plug back in, `CLEAR` |
| Jam (open) | Clamp a block of wood where the flag hits it before the open switch, press Open | Stops within about a second, closes, and opening is blocked ("LOCKOUT"). Remove the block, `CLEAR` |
| Jam (close) | Block the flag on its way closed | Stops, waits 2 s, tries once more, then stops with a FAULT. Remove the block, `CLEAR` |
| Button | Hold the close button | Closes |

Either the 4 A software cutoff or the encoder stall check can catch a jam.
Verify both; low PWM duty does not guarantee low peak motor current.

## Stage 8. Seestar power-on press

1. Tape the servo next to the Seestar's power button. Red to rail B, brown to ground, orange to GP15.
2. In `pico/config.py`, adjust `SERVO_REST_DEG` (20) and `SERVO_PRESS_DEG` (70) so the arm just clears the button at rest and presses it firmly at the press angle.
3. With the Seestar off, try the default `PRESS 2000` in the monitor. Wait for it to start before trying again; a long press can also turn it off.
4. Write down the shortest press that turns it on. Put it in `pod.json` as `"seestar": {"press_ms": ..., "host": "<seestar's IP>", "auto_power_on": true}` only once it's reliable.
5. Check the "is it on?" test: with `host` set, the page's "Seestar answering" should say yes while it's on. If it always says no, the Seestar isn't listening on port 4700 on your network; leave `auto_power_on` false and tell me.

## Stage 9. Full dress rehearsal

1. Put your real latitude and longitude in `pod.json` and run without `--bench`: `sudo /home/pi/pod-venv/bin/python -m podctl --config /home/pi/pod.json`.
2. Press **Auto**. After dark, with a clear forecast, it asks the lid guard to open. In daylight the page says "daytime".
3. Through the night (or a shortened version): mist the rain sensor and check it closes and waits 10 minutes after drying before reopening; unplug the wall and check it closes; bring the battery-low contact closed (or short GPIO24 to ground briefly) and check it closes and the Pi shuts down.
4. Try **NEAF demo**: it opens for 40 s and closes for 20 s on a loop, with the show lights. Rain, power and the button still close it.
5. When everything passes: install `pod.service` (README.md) so it starts at boot.

Things to report back after the visit: the AC OK and battery-low polarity, the
RG-9's exact reply lines, `OPEN_DIR_PIN_HIGH` and `ENCODER_SIGN`, the open
count, the Seestar press length and whether it charges at full speed.
