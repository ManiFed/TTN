# TTN Pod — self-review

## v0.2 status (2026-12-06)

Issues 1–4 below are addressed in the CAD and controller:

| # | v0.1 problem | v0.2 change | Checked by |
|---|---|---|---|
| 1 | Servo holds 11.6 kg·cm all night; a power cut drops the shells | Printed stop pins on both brackets catch the ear at ~118°. Past ~48° gravity rests the shell on them. The controller switches the servos off at both ends and goes slowly through the over-center zone | Collision test: first contact at 118°, on both stops at once. Controller tested without hardware |
| 2 | Ear hangs on a 4 mm flange | Ear now has a 5 mm strap up the outside of the dome wall to 75 mm, bolted through the wall into a 4 mm pad on the panel, plus the original 2 flange bolts | Renders; exports clean |
| 3 | Bracket touches the base on an 8 mm edge, no holes | Curved saddle foot, 40 × 80 mm, 7 mm thick, 4 bolts; holes built into the base segments; 6 mm pad inside the wall behind each foot | Renders; drum0–5 export clean |
| 4 | Servo and bearing hard to line up | Bolt-bracket holes slotted ±3 mm; hand-swing check in ASSEMBLY step 4 | Not testable in CAD: needs the hinge-corner test print |

Swing collision test (one shell against the base, all 4 brackets and the
sky eye): resting contact at 0°, nothing from 2° to 117°, stops engage
at 118°. Seestar clearance is unchanged (22 mm pointing up, 60 mm
parked, with the guessed sizes).

**Still not known until something is printed:** the strength of printed
parts under load, real servo behavior, and the Seestar's real size and
reach (issue 10). The hinge-corner test at the bottom is still the
right next step before buying everything.

---

# v0.1 review (original)

Checked on 2026-12-06 by computing the real part masses from the STLs,
running a collision test through the whole swing, and reading the
design and code against how the parts will actually behave.

Verdict: **don't order parts for v0.1 as drawn.** The mechanism will
move, but it will wobble, the servos will run hot holding the shells
open, and the hinge mounts are the weak point. Issues 1–4 need a v0.2 of
the CAD. 5–9 are already fixed in the files.

## Needs a redesign (v0.2)

**1. The servo holds the heaviest load all night.**
The shell weighs about 685 g. Gravity torque on the servo through the
swing (computed from the STL):

| Angle | 0° | 30° | 48° | 90° | 135° (open) |
|---|---|---|---|---|---|
| kg·cm | 8.9 (holds it shut) | 4.0 | 0 (over center) | −7.5 | **−11.6 (worst)** |

The worst point is exactly where it stays while observing. That's about
40% of the DS3235's stall torque, held for hours, so expect heat, buzz,
1–2 A draw and gear wear. And if the power cuts while it's open, the
servo goes limp and the shells crash down past 135°.
*Fix:* printed **hard stops** on the brackets at the open angle. Past
48° gravity pushes the shell onto the stop, so the servo can switch off
once there (and when closed, where gravity holds it shut). Power loss is
then harmless too.

**2. The hinge ear hangs on a thin flange.**
Each ear bolts to the shell with two M4s, 14 mm apart, through a 4 mm
printed rim flange, and that flange carries the whole shell. Printed
layers peel apart under that kind of load.
*Fix:* make the ear a long gusset that also bolts up the shell wall, or
thicken the panel in a pad around the ear.

**3. The brackets touch the base along an 8 mm edge.**
They're held by two M4s through a 4 mm wall at an angle, and there are no
holes for them yet. They'll rock, which knocks the servo and bearing out
of line.
*Fix:* a wide saddle foot that hugs the curve, bolt holes built into the
drum segments, and a rib inside the drum behind each bracket.

**4. Servo and bearing must line up across 28 cm.**
They're on two separately bolted printed brackets. Any misalignment side-loads
the servo and makes the hinge bind.
*Fix:* follows mostly from 3. Also give the bearing bracket slotted holes
so it can be lined up on assembly.

## Fixed in the files now

5. **Ear corners hit the base rim** in the first ~10° of opening (found
   by the collision test, ~1 mm). Notch widened. Re-test: no contact
   from 2° to 135°, and only resting contact when closed.
6. **Bearing side had 15 mm of sideways play** (bearing face to ear), and a normal washer would
   rub the bearing's shield. Added a spacer and a shim washer (BOM,
   ASSEMBLY step 4).
7. **74AHCT125 enable pin not wired** (LEDs would stay dark). Added to the
   wiring rules.
8. **No drill step for the bracket holes**, and servo orientation was
   ambiguous. Added to ASSEMBLY step 4, plus a hand-swing check before
   power.
9. **Controller** (already updated in the file): closing cuts short an
   opening, rain aborts an opening, startup doesn't snap the shells, and
   the web page needs a token.

## Open questions only measuring can answer

10. **Seestar poses in between.** Only straight-up and parked are
    checked. If the scope points low toward one side, the tube may reach
    past the dome. Measure its full reach, or have the dome refuse to
    close unless the node says the Seestar is parked. That interlock
    isn't in the controller yet.
11. **The cloud sensor sees the dome.** The common GY-906 has a ~90° view,
    so it reads the warm dome wall as well as the sky. That's fine for a
    demo. Real cloud sensing needs the narrow 5–10° version (noted in
    the BOM).
12. **Real weight.** The masses assume solid walls. Putty and paint add
    maybe 10%, which makes issue 1 worse.

## What would make this trustworthy before buying everything

- Do v0.2 (issues 1–4).
- Print **one hinge corner** first: one drum_notched segment, one
  bracket_servo, one ear_servo and a quarter of a panel. Then buy **one**
  servo (~$25) and test it: does it swing smoothly, does the bracket
  hold, does the servo stay cool at the stop?
- Measure the Seestar (issue 10).
- Then order everything else.
