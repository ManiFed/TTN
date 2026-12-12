# TTN Pod v0.2 — parts list (demo build)

Goal: a unit that looks finished and opens/closes reliably at NEAF.
Not weatherproof yet. Prices are rough estimates from memory (late 2026):
check each one before you buy. "Or equivalent" means any part with the same
spec works.

**Buy in the order in TEST_PLAN.md**: calipers first, then one servo,
one bearing and small hardware for the fit-test coupon, then the rest
only after the hinge-corner test passes.

## Printed (your cousin)

| Part (`part=` in pod.scad) | Qty | Material | Est. filament |
|---|---|---|---|
| `coupon` — fit test, print FIRST | 1 | same as the real parts | tiny |
| `panel` — dome eighth | 4 (2 mirrored) | PETG, white (ASA later for outdoors) | ~1.3 kg total |
| `drum0` … `drum5` — base segments | 1 of each | PETG, dark grey | ~1.4 kg total |
| `ear_servo` | 2 (1 mirrored) | ASA/PETG, 5 walls, 40% infill | small |
| `ear_bolt` | 2 (1 mirrored) | same | small |
| `bracket_servo` | 2 (1 mirrored) | same | small |
| `bracket_bolt` | 2 (1 mirrored) | same | small |
| `pedestal` | 1 | same | small |
| `sky_eye` | 1 | same | small |

About 3.5 kg of filament: 2 spools white, 2 dark grey, ~$80–110.
**Printer must have a bed of at least 250 × 250 mm** (a Bambu P1S/X1C/X1E
fits at R = 240). Smaller bed: lower `R` in pod.scad, or ask me to split
the panels into more pieces.

## Electronics

| Part | Spec | Qty | Est. |
|---|---|---|---|
| Raspberry Pi 5, 4 GB | | 1 | $60 |
| Official Pi 27 W USB-C power supply | | 1 | $12 |
| Pi 5 Active Cooler | | 1 | $5 |
| microSD card | 32 GB, A2 | 1 | $10 |
| Servo | DSServo DS3235SG (35 kg·cm, 180°, 25T spline) or equivalent | 2 | $50 |
| Servo horn | 25T aluminum round/disc horn | 2 | $10 |
| Servo tester | 3-channel knob-type servo tester (for the hinge-corner test) | 1 | $8 |
| Servo driver | Adafruit PCA9685 16-channel (#815) or equivalent | 1 | $15 |
| 12 V supply | 12 V 5 A brick, 5.5×2.1 mm barrel | 1 | $15 |
| Buck converter → 6 V | 12 V in, ≥10 A out, adjustable (servos) | 1 | $12 |
| Buck converter → 5 V | 12 V in, ≥5 A out (LED ring) | 1 | $10 |
| LED strip | WS2812B, 5 V, 60 LED/m, 2 m, IP30 | 1 | $15 |
| Level shifter | 74AHCT125 (DIP) | 1 | $2 |
| Sky sensor | GY-906 MLX90614 IR module. The common 90° version sees the dome as well as the sky: fine for the demo; a narrow 5–10° version (MLX90614ESF-DCI or -BCF) is needed for real cloud sensing | 1 | $12 (narrow: $30–50) |
| Rain sensor | FC-37 / YL-83 board + comparator module | 1 | $3 |
| Panel-mount barrel jack | 5.5 × 2.1 mm | 1 | $3 |
| Small parts | 1000 µF 10 V capacitor, 470 Ω resistor, half-size breadboard or perfboard | — | $8 |
| Wire | 18 AWG red/black (power), 22 AWG (signal), Dupont jumpers | — | $15 |
| Wago 221 lever connectors | assorted | 1 pack | $10 |
| Power strip | the Pi, the 12 V brick and the Seestar charger all plug in here | 1 | $10 |

## Hardware

| Part | Qty | Est. |
|---|---|---|
| 608ZZ bearings | 2 (pack of 10) | $6 |
| M8 × 50 bolt + M8 nyloc nut + 8×12 mm shim washer + 15 mm long M8 spacer (outside diameter 11 mm or less, to pass through the bracket's 12 mm hole) | 2 sets | $8 |
| M4 button-head stainless assortment (10–30 mm) + nuts + washers. Needs at least 16 × M4×20 (bracket feet) and 24 × M4×16 (ears, segment joints) | 1 kit + extra 20 mm bolts | $20 |
| M3 assortment (8–16 mm) | 1 kit | $10 |
| M3 brass heat-set inserts (M3 × 5.7) | 1 pack | $10 |
| 3/8"-16 × 3/4" bolt (Seestar mount — check your thread) | 1 | $2 |
| 1/2" (12 mm) plywood, 2 ft × 2 ft | 1 | $15 |
| M8 leveling feet + M8 T-nuts | 4 | $12 |
| #8 × 3/4" wood screws | 1 box | $5 |
| Double-sided foam tape, zip ties, adhesive cable clips | | $10 |

## The "looks manufactured" finish (worth it for NEAF)

| Part | Est. |
|---|---|
| Spot glazing putty (for print lines and seams) | $10 |
| Sandpaper 220 / 400 / 800 | $10 |
| Filler primer spray, 2 cans | $20 |
| Satin white spray (dome) + satin graphite (base), 2 cans each | $35 |
| Clear satin topcoat | $12 |

## Measuring, step 0 (buy now)

| Part | Est. |
|---|---|
| Digital calipers | $20 |

## Totals (not counting the Seestar or printer time)

| | Est. |
|---|---|
| Filament | $80–110 |
| Electronics | $290 |
| Hardware | $90 |
| Finish | $85 |
| **Total** | **≈ $550–600** |

Add the Seestar S50 (~$500) for a complete unit: **≈ $1,050–1,100**.
