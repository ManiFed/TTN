# Archived features

Removed from this repository on 2026-12-05 because they were not going to be
used in practice yet. The code, tests and a patch of the removed wiring are in
the private repository `ManiFed/TTN-archive`. This repository's history before
the removal also still contains them.

| Feature | State when removed |
|---|---|
| Asteroid astrometry and MPC reports | switched off (no observatory code) |
| Disconnected-night autonomy (signed offline plans) | switched off |
| AI scoring-weight tuning and CHORUS Ring 2 | switched off / no proposals source |
| GCN transient event tiling (gravitational waves, GRBs, neutrinos) | consumer on, live dispatch off |
| Frame uploads from other cameras (companion, solver worker, triage) | needed its own worker service |
| Occultation array design | document only |

Design documents elsewhere in `docs/` and at the repository root may still
describe these. Database tables they used are left in place, unused.

Still here: scheduling (CHORUS), photometry, AAVSO submission, the survey and
discovery candidates, live fleet reflow and confirmation, photometric
calibration, and the stored scheduler weights.
