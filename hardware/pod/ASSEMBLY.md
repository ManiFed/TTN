# TTN Pod v0.2 — how to build it

A demo unit for NEAF: a white butterfly dome on a dark base that opens
like wings, glows green while observing, and slams shut when you spray
the rain sensor. Not weatherproof yet: keep it out of real rain.

Files in this folder:
- `pod.scad` — every printed part, parametric (OpenSCAD, free)
- `export_stls.sh` — exports all the STLs into `stl/`
- `BOM.md` — what to buy
- `pod_controller.py` — runs on the Pi: servos, lights, rain auto-close, Open/Close web page

**Status: designed, never built.** Nothing here has been printed or
powered up. Step 0 exists so you find mistakes for $20, not $600.

---

## How it works

```
         shell (closed)                       shells open ~135°
           _______                      \                       /
         /    |    \                     \_____           _____/
        |     |     |                          |  Seestar  |
  pivot o-----+-----o pivot            pivot o-+-----------+-o pivot
        |   base    |                        |    base     |
        |___________|                        |_____________|
          ~~~ LED ring ~~~
```

- Dome: R = 240 mm (48 cm across). Each half ("shell") is two printed
  eighth-panels bolted together.
- Each shell hinges on its **outer** edge. One servo drives it at one
  end; a bearing carries the other end.
- Base: six printed arc segments around a plywood floor, 20 cm tall.
  The Seestar sits low inside it so that it clears the dome when
  pointing straight up.
- Electronics sit on the plywood floor around the Seestar pedestal. Any
  base segment unscrews to get to them.

---

## Step 0 — Check it fits (before you buy anything else)

1. **Measure the Seestar** with calipers:
   - parked (folded) length, width, height
   - base to its highest point when it points straight up (in the
     Seestar app)
   - farthest any part reaches from the center of the base at any angle
   - the thread under it (S50: likely 3/8"-16; check)
2. Put the numbers into `pod.scad`: `s50_folded`, `s50_zenith_h`,
   `seestar_bolt`.
3. Install OpenSCAD (openscad.org), open `pod.scad`, set
   `part = "check"`, press F5. The orange Seestar dummy must sit fully
   inside the see-through dome with at least 15 mm to spare.
   The console also prints the exact clearance (`CLEARANCE pointing up: …`).
   With the guessed sizes it reads 22 mm pointing up and 60 mm parked. If it
   doesn't, raise `drum_h` or `R` and check again.
4. Ask your cousin for the printer's **bed size** and whether it can
   print **ASA** (it needs an enclosed printer; otherwise use PETG). An
   eighth-panel is about R × R × R, so R = 240 needs a 250 mm bed.
5. Set `part = "assembly"` and try `open_deg = 135`. Check that the
   shells swing out and don't hit the base, the brackets or each other.

Then follow the gates in `TEST_PLAN.md`: fit-test coupon, then one
hinge corner, then everything else.

---

## Step 1 — Print

Run `./export_stls.sh` (or in OpenSCAD: set `part`, press F6, then
File › Export › STL for each one).

| Part | Qty | Orientation / settings |
|---|---|---|
| panel | 4: print 2, then mirror in the slicer and print 2 more | Rim flange down on the bed. Tree supports for the upper curve. 3 walls, 15% gyroid. |
| drum0 … drum5 | 1 of each (each is different: built-in bracket holes) | Standing upright, bottom flange down. No supports except the LED step. 3 walls. |
| ear_servo, ear_bolt | 2 each (mirror one of each) | Flat side down. 5 walls, 40% infill: they carry the load. |
| bracket_servo, bracket_bolt | 2 each (mirror one of each) | Flat plate down. 5 walls, 40%. |
| pedestal | 1 | Flange down. |
| sky_eye | 1 | Wide end down. |

Test-fit one servo in a `bracket_servo` and one bearing in a
`bracket_bolt` **before** printing the big parts. If they're too tight
or too loose, change `servo_L`, `servo_W` or `b608_d` and reprint.

---

## Step 2 — Base

1. Cut a circle of radius **233 mm** (R − 7) from the 1/2" plywood. A
   jigsaw does it: have an adult do the cutting.
2. Fit the 4 M8 T-nuts underneath, near the edge, and screw in the
   leveling feet.
3. Bolt the 6 segments together through their end tabs (M4 × 16 with
   nuts, 3 per joint) to make a ring, in order drum0, drum1 … drum5,
   going counterclockwise when seen from above. drum0 starts at "east"
   (+x). The notched segments (0, 2, 3, 5) sit under the four hinge
   ears; 1 and 4 sit at the seam line. Each notched segment has 4 holes
   and a thick pad inside where a bracket bolts on.
4. Set the ring on the plywood and screw down through the bottom
   flanges (#8 × 3/4").
5. Press M3 heat-set inserts into the top-flange holes with a soldering
   iron.
6. Screw the `pedestal` to the center of the plywood. Bolt the Seestar
   on with the 3/8" bolt from below. Don't do the final tightening yet.

## Step 3 — Dome shells

1. Bolt two `panel`s (one normal, one mirrored) together through the
   joining flange with M4 × 12. That makes one shell. Do the same for
   the second shell.
2. Bolt an `ear_servo` at the +y end of each shell and an `ear_bolt` at
   the −y end:
   - 2 × M4 × 16 up through the ear into the rim flange
   - 2 × M4 × 16 through the strap and the dome wall into the thick pad
     inside (button head outside, washer and nut inside)
   The strap carries most of the load. Don't skip those two bolts.
3. Press an M8 nyloc into each `ear_bolt` nut trap.
4. Bolt a metal servo horn onto each `ear_servo` (M3, 4 per horn).

## Step 4 — Hinges

1. Bolt one `bracket_servo` and one `bracket_bolt` onto the outside of
   the drum on each side. The curved foot sits on the 4 built-in holes:
   4 × M4 × 20 each, washers and nuts inside. Servo brackets go at +y
   and bolt brackets at −y, matching the ears. Tighten the servo
   brackets fully; leave the bolt brackets loose for now (their holes
   are slotted for lining up, in step 5).
2. Press a 608 bearing into each `bracket_bolt`.
3. Mount a servo in each `bracket_servo` (M4 through the servo tabs),
   spline facing in toward the dome.
4. **Center the servos before you attach anything.** Run step 6's
   calibrate mode, set each servo to its "closed" angle, then attach.
5. Lower a shell into place: horn onto the servo spline (and the horn
   screw), and the M8 bolt through the bearing into the nyloc in the
   ear. Snug the bolt, but leave the shell free to swing.
   - Bolt side, from the head: M8 bolt → 8×12 mm shim washer (touches
     only the bearing's inner ring) → bearing → a 15 mm long M8 spacer
     (11 mm outside diameter or less, so it passes through the bracket)
     to fill the gap between bracket and ear → ear → nyloc. Without the
     spacer the shell slides sideways; with a normal washer the head rubs
     the bearing's shield.
   - Servo side: the spline sits about 10 mm from one end of the servo
     body. Put that end toward the hinge axis, so the spline lines up
     with the bearing on the other side.
   - Swing each shell by hand before connecting power. It should move
     freely through the full range. If it binds, slide the bolt bracket
     up or down in its slots until it swings freely, then tighten its
     4 bolts.

## Step 5 — Lights and sensors

1. Stick the LED strip into the channel around the bottom of the drum.
   Feed the wires in through the cable hole. Data goes in at the arrow
   end.
2. Glue the GY-906 into the `sky_eye` window, looking straight up. Stick
   the rain board on top. Bolt the sky eye to the outside of the drum
   at the seam line (x = 0).

## Step 6 — Wiring

```
 wall ──► power strip ──► Pi 27 W USB-C ───────────────► Raspberry Pi 5
                    ├──► Seestar charger (USB-C) ───────► Seestar
                    └──► 12 V 5 A brick ──► barrel jack ──┬─► buck 6 V ──► PCA9685 V+ / GND (servo power)
                                                          └─► buck 5 V ──► LED strip 5 V / GND (+1000 µF cap)

 Pi pin 1 (3.3 V) ──► PCA9685 VCC, GY-906 VIN, rain board VCC
 Pi pin 3 (SDA)   ──► PCA9685 SDA, GY-906 SDA
 Pi pin 5 (SCL)   ──► PCA9685 SCL, GY-906 SCL
 Pi pin 11 (GPIO17) ◄── rain board DO
 Pi pin 19 (GPIO10 MOSI) ──► 74AHCT125 in ──► 470 Ω ──► LED DIN   (74AHCT125 powered from 5 V)
 Pi GND ── ALL grounds tied together (buck 6 V, buck 5 V, PCA9685, LEDs, sensors)
 Servos ──► PCA9685 channel 0 (east), channel 1 (west)
```

Rules:
- **Set each buck converter's voltage with a multimeter before
  connecting anything to it.** 6.0 V for the servos, 5.0 V for the LEDs.
- Servo power goes to the PCA9685's green V+ terminal, **never** to the
  Pi.
- All grounds connect together, or nothing works right.
- 74AHCT125: tie the 1OE pin (pin 1) to GND, or the LED data never gets
  through. Power it from the 5 V buck (pin 14) with GND on pin 7.
- Everything in this design runs at 12 V or less. The only mains power
  is the bricks plugged into the power strip.

## Step 7 — Software

On the Pi (Raspberry Pi OS Bookworm):

```bash
sudo raspi-config        # Interface Options → enable I2C and SPI, then reboot
python3 -m venv ~/pod
~/pod/bin/pip install adafruit-circuitpython-servokit adafruit-circuitpython-neopixel-spi adafruit-circuitpython-mlx90614 gpiozero lgpio
~/pod/bin/python pod_controller.py --calibrate
```

1. In calibrate mode, find each shell's angles. Start near 90 and step
   5° at a time, then 1° near the ends.
   - **closed:** the shell just sits on the rim
   - **open:** the ear just touches both printed stop pins (about 118°
     of swing), **plus 3°** so it presses lightly onto them
   After each move the controller switches the servos off: gravity
   holds the shell on the rim when closed and on the stops when open.
2. Write them into `SHELLS` at the top of `pod_controller.py`.
3. Run `~/pod/bin/python pod_controller.py` and open
   the `http://<pi-address>:8080/?token=...` link it prints on your phone (the token is random each start; pass `--token` to pick one): Open / Close buttons and
   live status.
4. The TTN node software also runs on this Pi and talks to the Seestar
   over Wi-Fi, as it does today. Hooking the dome into the node's
   open/close logic is the next software step.

## Step 8 — Finish (the part people see)

1. Take the shells off.
2. Fill the print lines and the panel seam with glazing putty, then
   sand: 220 → 400.
3. Spray filler primer, sand at 400, primer again.
4. Spray satin white on the shells, satin graphite on the base, then
   clear satin on both.
5. Let it cure for a week before handling it a lot.

---

## Demo checklist for NEAF

- [ ] Runs 200 open/close cycles in a row without a skip or a stall
- [ ] Spraying the rain board shuts it from fully open in under 6 s
- [ ] Servos are cool to the touch after the dome has sat open for an hour
- [ ] Opens and closes with the Seestar inside and nothing touches
- [ ] Light ring: green when open, amber when closed
- [ ] Spares in the bag: 1 servo, horn screws, M8 nyloc, 5 V and 6 V bucks

## Known risks in v0.2

See REVIEW.md for the full self-review. The biggest open items:

- **Servo torque in motion.** Peak gravity load is ~11 kg·cm against
  35 kg·cm stall. It only pushes that hard while moving now, since the
  stops take the load when open. If a shell struggles, thin `wall` or
  move to a 60 kg·cm servo (DS5160; needs a bigger bracket pocket).
- **The Seestar dimensions in pod.scad are guesses.** Step 0 fixes
  that.
- **Panel seam** between the two eighths: visible unless you do step 8.
- **Power cut while open:** the shells stay resting on their stops (no
  crash). The dome can't close until power is back, so the outdoor
  version still needs a battery.
