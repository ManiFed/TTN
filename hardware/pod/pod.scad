// TTN Pod — demo enclosure for a ZWO Seestar S50
// Butterfly clamshell: two quarter-dome shells, each hinged on its OUTER
// rim edge, swing up and out ~135 degrees like wings.
//
// Every printed part is in this one file. Pick one with `part`, e.g.
//   openscad -D 'part="panel"' -o panel.stl pod.scad
// export_stls.sh does all of them. part="assembly" shows the whole thing,
// part="check" shows the Seestar clearance dummy inside the dome.
//
// UNITS: mm.  STATUS: v0.2, never printed. Measure before you print (see
// ASSEMBLY.md step 0) and change the parameters below to match.

part = "assembly";   // coupon | panel | ear_servo | ear_bolt | drum0..drum5 | bracket_servo | bracket_bolt | pedestal | sky_eye | assembly | check
open_deg = 0;        // assembly preview only: 0 closed, open_stop (120) fully open

// ---------- main dimensions ----------
R        = 240;   // dome outer radius. Eighth-panel is ~R x R x R: must fit the bed
wall     = 2.6;   // dome wall. Thinner = lighter for the servo
drum_h   = 200;   // base height: floor (top of plywood) to rim
drum_t   = 4;     // base wall
drum_segs = 6;    // base printed as this many arc segments
flange_w = 12;    // inward bolting flanges
flange_t = 4;
gap      = 1.0;   // clearance at the center seam
pivot_out = 14;   // hinge axis distance outside the dome surface
pivot_y  = 120;   // hinge ears sit at y = +/- this
ear_t    = 10;    // ear thickness (along y)

// ---------- bought parts (CHECK against what arrives) ----------
servo_L = 40.5; servo_W = 20.5;          // DS3235 body, shaft axis = "height"
servo_tab_dx = 49.5; servo_tab_dz = 10;  // tab hole spacing
servo_shaft_off = 10.2;                  // shaft center from body center along L
horn_pcd = 16; horn_center_d = 9;        // 25T metal disc horn bolt circle
horn_stack = 17;                         // tab face to horn face
b608_d = 22.2; b608_t = 7;               // 608ZZ bearing
m3 = 3.4; m4 = 4.5; m8 = 8.4; insert_m3 = 4.2;
seestar_bolt = 9.8;                      // 3/8"-16 clearance. CHECK your Seestar's thread

$fn = 96;

// ======================================================================
// Dome panel: one eighth of a sphere (x>0, y>0, z>0). Print 4.
// Two make one shell (mirror the second in the slicer, or print
// part="panel" twice and flip one: it is symmetric in y once mirrored).
module panel() {
  difference() {
    union() {
      // shell
      intersection() {
        difference() { sphere(r=R); sphere(r=R-wall); }
        translate([gap/2, 0, 0]) cube([R, R, R]);
      }
      // rim flange (rests on the base rim)
      intersection() {
        difference() { cylinder(r=R-0.01, h=flange_t); cylinder(r=R-flange_w, h=flange_t); }
        translate([gap/2, 0, 0]) cube([R, R, R]);
      }
      // center seam flange (x = 0 side, cosmetic stiffener)
      intersection() {
        difference() { sphere(r=R-0.01); sphere(r=R-flange_w); }
        translate([gap/2, 0, 0]) cube([flange_t, R, R]);
      }
      // v0.2: 4 mm pad inside the wall where the ear strap bolts on
      intersection() {
        difference() { sphere(r=R - wall + 0.01); sphere(r=R - wall - 4); }
        translate([0, pivot_y - strap_w/2 - 2, 15]) cube([R, strap_w + 4, strap_h - 10]);
      }
      // joining flange where the two eighths of a shell meet (y = 0)
      intersection() {
        difference() { sphere(r=R-0.01); sphere(r=R-flange_w); }
        translate([gap/2, 0, 0]) cube([R, flange_t, R]);
      }
    }
    // M4 holes along the y=0 joining flange, every 30 degrees
    for (a = [15:30:75]) rotate([0, -a, 0])
      translate([R - flange_w/2, -1, 0]) rotate([-90, 0, 0]) cylinder(d=m4, h=flange_t+2);
    // M4 holes through the wall for the ear strap
    for (p = strap_pts()) along(p) cylinder(d=m4, h=40, center=true);
    // M4 holes in the rim flange for the ear (near y = pivot_y)
    for (dy = [-7, 7]) {
      y = pivot_y + dy;
      translate([sqrt(R*R - y*y) - flange_w/2, y, -1]) cylinder(d=m4, h=flange_t+2);
    }
  }
}

// ======================================================================
// v0.2 hinge geometry shared by ears, brackets and the drum
open_stop = 120;          // shells rest on a printed stop at this angle
stop_r = 38;              // stop pin: distance from the pivot axis
stop_phi = 11;            // stop pin: angle above horizontal, outboard (tuned by collision test)
stop_d = 10;
strap_t = 5;              // ear strap thickness, outside the dome wall
strap_h = 75;             // ear strap height up the wall
strap_w = 20;
saddle_t = 7;             // bracket foot thickness
saddle_z = [-95, -15];    // bracket foot height range (rim = 0)
saddle_len = 40;          // bracket foot length along y
function px() = R + pivot_out;
function on_sphere(y, z, r) = [sqrt(r*r - y*y - z*z), y, z];
// orient a z-axis cylinder along direction p (from the origin)
module along(p) {
  translate(p) rotate([0, acos(p[2]/norm(p)), atan2(p[1], p[0])]) children();
}
module radial_h(y, z, r, d, len) {   // horizontal radial hole through a cylinder wall
  x = sqrt(r*r - y*y);
  translate([x, y, z]) rotate([0, 90, atan2(y, x)]) cylinder(d=d, h=len, center=true);
}
// bracket foot y ranges (servo side +y, bolt side -y)
function servo_face() = pivot_y + ear_t/2 + horn_stack;
function bolt_face() = -(pivot_y + ear_t/2 + 8) - 8;
function saddle_y(side) = side > 0 ? [servo_face(), servo_face() + saddle_len]
                                   : [bolt_face() - saddle_len + 8, bolt_face() + 8];
function saddle_holes(side) = let(y = saddle_y(side))
  [for (yy = [y[0] + 10, y[1] - 10]) for (z = [saddle_z[0] + 15, saddle_z[1] - 15]) [yy, z]];

// ======================================================================
// Hinge ears (v0.2): the under-flange block PLUS a strap that runs up the
// outside of the dome wall and bolts through it into a pad on the panel.
module strap() {
  intersection() {
    difference() { sphere(r=R + strap_t); sphere(r=R + 0.2); }
    translate([0, pivot_y - strap_w/2, 0]) cube([R + 20, strap_w, strap_h]);
  }
}
function strap_pts() = [for (z = [28, 58]) on_sphere(pivot_y, z, R)];
module ear_body() {
  x0 = sqrt(R*R - pivot_y*pivot_y) - flange_w;
  difference() {
    union() {
      hull() {
        translate([x0, pivot_y - 10, -8]) cube([flange_w + 4, 20, 8]);
        translate([px(), pivot_y - ear_t/2, 0]) rotate([-90, 0, 0]) cylinder(r=15, h=ear_t);
      }
      strap();
      // web from the pivot boss up to the strap
      hull() {
        translate([px(), pivot_y - ear_t/2, 0]) rotate([-90, 0, 0]) cylinder(r=15, h=ear_t);
        intersection() { strap(); translate([0, 0, 0]) cube([R + 20, R, 30]); }
      }
    }
    // keep the dome surface clear (above the rim only)
    intersection() { sphere(r=R + 0.2); translate([-R, -R, 0]) cube([2*R, 2*R, R]); }
    // bolts up into the rim flange
    for (dy = [-7, 7]) {
      y = pivot_y + dy;
      translate([sqrt(R*R - y*y) - flange_w/2, y, -30]) cylinder(d=m4, h=60);
    }
    // radial bolts through the strap and the dome wall
    for (p = strap_pts()) along(p) cylinder(d=m4, h=40, center=true);
  }
}
module ear_servo() {
  difference() {
    ear_body();
    translate([px(), 0, 0]) rotate([-90, 0, 0]) {
      cylinder(d=horn_center_d, h=400);
      for (a = [0:90:270]) rotate([0, 0, a + 45])
        translate([horn_pcd/2, 0, 0]) cylinder(d=m3, h=400);
    }
  }
}
module ear_bolt() {
  difference() {
    ear_body();
    translate([px(), 0, 0]) rotate([-90, 0, 0]) cylinder(d=m8, h=400);
    // nyloc nut trap on the inner face
    translate([px(), pivot_y - ear_t/2 - 1, 0]) rotate([-90, 0, 0]) cylinder(d=15.2, h=4.5, $fn=6);
  }
}

// ======================================================================
// Base drum segment (60 degrees). v0.2: each of the 6 is different
// (drum0 ... drum5), because the bracket holes are built in. Print one of each.
// Top rim flange carries the dome; bottom flange screws to the plywood;
// the step at the bottom outside is the LED channel.
module drum(i=0) {
  notch = (i == 0 || i == 2 || i == 3 || i == 5);
  a = 360 / drum_segs;
  led_h = 14; led_d = 7;
  difference() {
    union() {
      rotate_extrude(angle=a) {
        // wall, with the LED step cut out at the bottom outside
        // (wall is thickened inward at the bottom so the recess keeps 7 mm of material)
        polygon([[R - led_d - 3, 0], [R - 3, 0], [R - 3, led_h], [R, led_h + 4],
                 [R, drum_h], [R - drum_t, drum_h], [R - drum_t, led_h + 4], [R - led_d - 3, led_h + 4]]);
        // top flange (dome rests here)
        translate([R - flange_w - 4, drum_h - flange_t]) square([flange_w + 4, flange_t]);
        // bottom flange (wood screws)
        translate([R - led_d - 18, 0]) square([18, flange_t]);
      }
      // v0.2: 6 mm thicker wall behind each bracket foot (inside)
      intersection() {
        rotate_extrude(angle=a) translate([R - drum_t - 6, 0]) square([6.1, drum_h]);
        rotate([0, 0, -i*a]) translate([0, 0, drum_h]) bracket_zones();
      }
      // end tabs for bolting segments together
      for (e = [0, a]) rotate([0, 0, e]) translate([R - drum_t - 14, (e == 0 ? 0 : -flange_t), 0])
        cube([14, flange_t, drum_h]);
    }
    // tab bolts M4 at 3 heights
    for (e = [0, a]) for (z = [30, drum_h/2, drum_h - 30])
      rotate([0, 0, e]) translate([R - drum_t - 7, -5, z]) rotate([-90, 0, 0]) cylinder(d=m4, h=10);
    // wood screws in the bottom flange
    for (t = [0.25, 0.75]) rotate([0, 0, a*t]) translate([R - led_d - 9, 0, -1]) cylinder(d=4.5, h=10);
    // heat-set inserts in the top flange (M3, dome hold-down clips)
    for (t = [0.5]) rotate([0, 0, a*t]) translate([R - flange_w/2 - 2, 0, drum_h - 8]) cylinder(d=insert_m3, h=9);
    // notch in the top of the wall + flange for a hinge ear (ears sit ~30 deg from the x axis)
    if (notch) rotate([0, 0, a/2]) translate([R - flange_w - 30, -20, drum_h - 11]) cube([flange_w + 34, 40, 12]);
    // v0.2: bracket bolt holes, built in
    rotate([0, 0, -i*a]) translate([0, 0, drum_h]) bracket_holes(4.5);
    // LED cable entry
    rotate([0, 0, a/2]) translate([R - 12, 0, 6]) rotate([0, 90, 0]) cylinder(d=6, h=20);
  }
}

// ======================================================================
// Hinge brackets (v0.2). A curved saddle foot hugs the drum and takes 4
// bolts; a stop pin catches the ear at open_stop so the servo can rest.
// Bracket zones/holes in GLOBAL coordinates (rim at z = 0), all 4 brackets.
module bracket_zones() {
  for (sx = [1, -1]) mirror([sx < 0 ? 1 : 0, 0, 0]) for (side = [1, -1]) {
    y = saddle_y(side);
    translate([0, y[0] - 6, saddle_z[0] - 6]) cube([R + 1, y[1] - y[0] + 12, saddle_z[1] - saddle_z[0] + 12]);
  }
}
module bracket_holes(d, slot=0) {
  for (sx = [1, -1]) mirror([sx < 0 ? 1 : 0, 0, 0]) for (side = [1, -1])
    for (h = saddle_holes(side)) hull() for (dz = [-slot, slot]) radial_h(h[0], h[1] + dz, R, d, 40);
}
module saddle(side) {
  y = saddle_y(side);
  intersection() {
    difference() { cylinder(r=R + 0.3 + saddle_t, h=400, center=true); cylinder(r=R + 0.3, h=401, center=true); }
    translate([0, y[0], saddle_z[0]]) cube([R + 20, y[1] - y[0], saddle_z[1] - saddle_z[0]]);
  }
}
module stop_pin(y0, y1) {
  translate([px() + stop_r*cos(stop_phi), min(y0, y1), stop_r*sin(stop_phi)])
    rotate([-90, 0, 0]) cylinder(d=stop_d, h=abs(y1 - y0));
}
module bracket_plate(y_face, side) {
  yc = y_face + 4;
  difference() {
    union() {
      hull() {
        translate([sqrt(R*R - yc*yc) - 2, y_face, saddle_z[0]]) cube([16, 8, saddle_z[1] - saddle_z[0]]);
        translate([px(), y_face, 0]) rotate([-90, 0, 0]) cylinder(r=22, h=8);
        // carry the stop pin root
        translate([px() + stop_r*cos(stop_phi), y_face, stop_r*sin(stop_phi)]) rotate([-90, 0, 0]) cylinder(d=stop_d + 8, h=8);
      }
      saddle(side);
    }
    cylinder(r=R + 0.3, h=1000, center=true);          // conform to the drum
  }
}
module bracket_servo() {
  y_face = servo_face();
  difference() {
    union() {
      bracket_plate(y_face, 1);
      stop_pin(pivot_y - ear_t/2 + 1, y_face + 1);
    }
    // servo body pocket, shaft on the pivot axis, shaft side facing the ear
    translate([px() + servo_shaft_off - servo_L/2, y_face - 1, -servo_W/2]) cube([servo_L, 10, servo_W]);
    for (sx = [-1, 1]) for (sz = [-1, 1])
      translate([px() + servo_shaft_off + sx*servo_tab_dx/2, y_face - 1, sz*servo_tab_dz/2])
        rotate([-90, 0, 0]) cylinder(d=m4, h=10);
    intersection() { bracket_holes(m4); translate([0, 0, -500]) cube(1000); }
  }
}
module bracket_bolt() {
  y_face = bolt_face();
  difference() {
    union() {
      bracket_plate(y_face, -1);
      translate([px(), y_face - 6, 0]) rotate([-90, 0, 0]) cylinder(d=b608_d + 8, h=14);  // bearing boss
      stop_pin(y_face + 7, -(pivot_y - ear_t/2 + 1));
    }
    translate([px(), y_face - 7, 0]) rotate([-90, 0, 0]) cylinder(d=b608_d, h=b608_t + 1);   // leaves a 7 mm lip
    translate([px(), y_face - 8, 0]) rotate([-90, 0, 0]) cylinder(d=12, h=30);
    // slotted (+/- 3 mm) so the bearing can be lined up with the servo
    intersection() { bracket_holes(m4, 3); translate([0, -1000, -500]) cube(1000); }
  }
}

// ======================================================================
// Seestar pedestal: screws to the plywood, Seestar threads on top.
pedestal_h = 25;
module pedestal() {
  difference() {
    union() {
      cylinder(d=110, h=pedestal_h);
      cylinder(d=150, h=5);
    }
    translate([0, 0, -1]) cylinder(d=seestar_bolt, h=pedestal_h + 2);
    translate([0, 0, -1]) cylinder(d=19, h=pedestal_h - 6);   // bolt head pocket from below
    for (a = [45:90:315]) rotate([0, 0, a]) translate([64, 0, -1]) cylinder(d=4.5, h=8);
  }
}

// ======================================================================
// Sky eye: pod on the rim holding the MLX90614 (looking straight up)
// and the rain sensor board on its sloped top.
module sky_eye() {
  // pod + a back plate that bolts to the drum wall at the seam (x = 0),
  // so it sits just outside the dome where both shells clear it
  difference() {
    union() {
      cylinder(d1=60, d2=46, h=40);
      translate([0, 0, 40]) cylinder(d=46, h=4);
      translate([-25, -34, -40]) cube([50, 8, 84]);               // back plate
    }
    translate([0, 0, 3]) cylinder(d1=52, d2=38, h=38);            // hollow
    translate([0, 0, 38]) cylinder(d=10.5, h=10);                 // GY-906 sensor window
    translate([0, -40, 14]) rotate([-90, 0, 0]) cylinder(d=7, h=20); // cable to the drum
    for (dx = [-15, 15]) translate([dx, -45, -25]) rotate([-90, 0, 0]) cylinder(d=m4, h=20);
    translate([0, -(R + 34), 0]) cylinder(r=R + 0.3, h=200, center=true, $fn=200); // conform to drum
  }
}

// ======================================================================
// Fit-test coupon: ~1 hour print. Prove every bought part fits BEFORE the
// big prints. Same pockets and holes as the real parts, same settings.
module coupon() {
  difference() {
    cube([130, 56, 8]);
    // servo pocket + tab holes (as in bracket_servo)
    translate([8 + 49.5/2 - servo_L/2 + 4, 28 - servo_W/2, -1]) cube([servo_L, servo_W, 10]);
    for (sx = [-1, 1]) for (sz = [-1, 1])
      translate([12 + 49.5/2 + sx*servo_tab_dx/2, 28 + sz*servo_tab_dz/2, -1]) cylinder(d=m4, h=10);
    // 608 bearing pocket with 7 mm lip... here 1 mm lip, it's a gauge
    translate([92, 28, 1]) cylinder(d=b608_d, h=8);
    translate([92, 28, -1]) cylinder(d=12, h=10);
    // horn bolt pattern + centre (as in ear_servo)
    translate([118, 14, -1]) { cylinder(d=horn_center_d, h=10);
      for (a = [45:90:315]) rotate([0, 0, a]) translate([horn_pcd/2, 0, 0]) cylinder(d=m3, h=10); }
    // M3, M4, M8, heat-set insert, Seestar 3/8" bolt
    translate([110, 34, -1]) cylinder(d=m3, h=10);
    translate([110, 44, -1]) cylinder(d=m4, h=10);
    translate([122, 40, -1]) cylinder(d=m8, h=10);
    translate([110, 52, 3]) cylinder(d=insert_m3, h=10);
    translate([92, 48, -1]) cylinder(d=seestar_bolt, h=10);
    // M8 nyloc trap (as in ear_bolt)
    translate([122, 40, 8 - 4.5]) cylinder(d=15.2, h=5, $fn=6);
  }
}

// ======================================================================
// Clearance dummy for a Seestar S50. These numbers are GUESSES:
// measure the real thing (ASSEMBLY.md step 0) and edit them.
s50_folded = [285, 130, 258];   // L x W x H, parked
s50_zenith_h = 380;             // base to the highest point when pointing straight up
module seestar_dummy() {
  z0 = pedestal_h;
  color("orangered", 0.5) translate([-s50_folded[0]/2, -s50_folded[1]/2, z0]) cube(s50_folded);
  color("orange", 0.3) translate([0, 0, z0]) cylinder(d=130, h=s50_zenith_h);
}

// ======================================================================
module shell(side) {   // side = +1 or -1 (x)
  px = side * (R + pivot_out);
  translate([px, 0, 0]) rotate([0, side * open_deg, 0]) translate([-px, 0, 0])
    mirror([side < 0 ? 1 : 0, 0, 0]) {
      color("white") { panel(); mirror([0, 1, 0]) panel(); }
      color("silver") { ear_servo(); mirror([0, 1, 0]) ear_bolt(); }
    }
}
module assembly() {
  // floor at z = -drum_h, rim at z = 0
  translate([0, 0, -drum_h]) {
    color("#3A4252") for (i = [0:drum_segs-1]) rotate([0, 0, i*360/drum_segs]) drum(i);
    color("tan") translate([0, 0, -12]) cylinder(r=R - 7, h=12);   // 1/2" plywood
    color("dimgray") translate([0, 0, 0]) pedestal();
    if (open_deg > 0) seestar_dummy();
  }
  for (side = [1, -1]) mirror([side < 0 ? 1 : 0, 0, 0]) {
    color("dimgray") { bracket_servo(); bracket_bolt(); }
  }
  shell(1); shell(-1);
  color("dimgray") translate([0, R + 34, -44]) sky_eye();
}

if (part == "panel") panel();
else if (part == "ear_servo") ear_servo();
else if (part == "ear_bolt") ear_bolt();
else if (part == "drum0") drum(0);
else if (part == "drum1") drum(1);
else if (part == "drum2") drum(2);
else if (part == "drum3") drum(3);
else if (part == "drum4") drum(4);
else if (part == "drum5") drum(5);
else if (part == "bracket_servo") bracket_servo();
else if (part == "bracket_bolt") bracket_bolt();
else if (part == "pedestal") pedestal();
else if (part == "sky_eye") sky_eye();
else if (part == "coupon") coupon();
else if (part == "check") {
  inner = R - wall;
  z_top = -drum_h + pedestal_h + s50_zenith_h;
  zen = inner - sqrt(65*65 + z_top*z_top);
  zf = -drum_h + pedestal_h + s50_folded[2];
  fold = inner - sqrt(pow(s50_folded[0]/2, 2) + pow(s50_folded[1]/2, 2) + zf*zf);
  echo(str("CLEARANCE pointing up: ", zen, " mm, parked corners: ", fold, " mm (want >= 15)"));
  %difference() { sphere(r=R); sphere(r=R-wall); translate([-R, -R, -2*R]) cube(2*R); }
  translate([0, 0, -drum_h]) seestar_dummy();
  %translate([0, 0, -drum_h]) difference() { cylinder(r=R, h=drum_h); cylinder(r=R-drum_t, h=drum_h+1); }
}
else assembly();
