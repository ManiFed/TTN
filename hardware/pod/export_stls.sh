#!/bin/sh
# Export every printed part to stl/. Needs OpenSCAD (openscad.org, free).
set -e
cd "$(dirname "$0")"
OPENSCAD=${OPENSCAD:-openscad}
mkdir -p stl
for p in coupon panel ear_servo ear_bolt drum0 drum1 drum2 drum3 drum4 drum5 bracket_servo bracket_bolt pedestal sky_eye; do
  echo "exporting $p"
  "$OPENSCAD" -D "part=\"$p\"" -o "stl/$p.stl" pod.scad
done
echo "done: stl/"
