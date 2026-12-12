# TTN Pod — path to a working NEAF demo

The CAD can't get you to 95% on its own. Printed parts, real servos and
the real Seestar only get proven by building them. What gets there is
building in a fixed order, with a cheap test at each step and time to
fix what the test finds. Each gate below is pass/fail. Don't move on
until it passes.

NEAF is in April 2027. Dates assume you start mid-December.

| Gate | When | Costs | Pass means | If it fails |
|---|---|---|---|---|
| **G0 Measure** | Dec 15 | $20 calipers | Seestar numbers in `pod.scad`; `part="check"` prints ≥ 15 mm clearance; cousin's printer bed ≥ 250 mm | Raise `drum_h`/`R`. Bed too small: ask me to split the panels |
| **G1 Coupon** | Dec 20 | 1 h print, 1 servo + 1 bearing + small hardware (~$45) | Servo drops into the pocket and the tab holes line up; bearing presses in snug; M3/M4/M8 bolts pass; insert melts in; nyloc sits in its trap; horn holes line up; 3/8" bolt passes | Change the matching size in `pod.scad` (`servo_L`, `b608_d`, `m4`, …), reprint the coupon. Costs a day |
| **G2 Hinge corner** | Jan 10 | drum0 + bracket_servo + ear_servo + 1 panel (~12 h print) | Bolted to a scrap board, the panel swings 0 → stop smoothly by hand; the bracket doesn't flex visibly when you push the panel; the servo lifts it (6 V buck + an $8 servo tester knob, no Pi needed) | Thicken whatever bends (`saddle_t`, `strap_t`, `wall`), reprint just that part. Two weeks of slack built in |
| **G3 Full mechanics** | Feb 1 | All prints + rest of the parts | Both shells, hand-swing check passes, calibrate done | Fix alignment with the slots / shims |
| **G4 Endurance** | Feb 15 | — | `pod_controller.py --cycle 200` finishes with no skip; servos only barely warm; nothing has loosened | Thicker part, Loctite on bolts, or the 60 kg·cm servo |
| **G5 Seestar inside** | Feb 22 | — | 20 cycles with the Seestar parked inside: nothing touches. Then point the Seestar around the sky with the dome open; nothing hits | Raise the pedestal / `drum_h`, or have the node park before closing |
| **G6 Looks** | Mar 15 | Paint (~$85) | Putty, primer, paint, cured | It's cosmetic: demo it unpainted |
| **G7 Dress rehearsal** | Apr 1 | — | Set up from the box in < 15 min; the full demo script 10 times in a row; rain spray closes it every time | Fix, repeat |

## Demo script (what you show at the booth)

1. The dome is closed, with the amber ring.
2. Tap Open on your phone. The wings swing up and the ring turns green.
3. The Seestar unparks and slews. The app (or a laptop beside it) shows
   the live image and what it's contributing.
4. Spray the rain sensor: it shuts in under 6 s and the ring turns amber.

## Fallbacks, so there's always a demo

- **Mechanism not reliable by G4 (Feb 15):** show it closed and opening
  by hand, with the Seestar running beside it, and a video of the cycle
  test. Still a strong booth.
- **A servo dies at the show:** spares are on the checklist. Swapping
  one takes 10 minutes (two horn screws, four tab bolts).
- **Booth Wi-Fi is bad:** the Pi can run its own hotspot. Set it up
  before the show (Raspberry Pi OS: nmcli hotspot).

## Material: use PETG for the demo unit

The demo is indoors, so PETG is fine. It's much easier to print large
parts in than ASA, which warps and needs an enclosed printer. That
makes G2/G3 more likely to pass the first time. Use ASA later for the
outdoor version.

## Confidence, honestly

| Stage | Chance it works first try | After its gate (with fixes) |
|---|---|---|
| Seestar fits | ~85% | ~99% |
| Bought parts fit the prints | ~70% | ~98% |
| Big prints come out right | ~75% (ASA) / ~85% (PETG) | ~95% |
| Hinge strong and smooth | ~75% | ~95% |
| Electronics + software | ~85% | ~97% |
| **All together** | **~30–35%** | **~85–90%** |
| **A good booth demo** (including fallbacks) | | **~95%+** |

Building straight from the files with no tests: about 1 in 3 everything
works the first time. Following the gates, with the slack built into the
dates, makes a working dome very likely. With the fallbacks, you have a
demo either way.
