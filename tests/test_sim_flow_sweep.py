"""
TEMPORARY diagnostic: run the NodeAgent flow on several sky fields in one rig
and report measured against true magnitudes, to find why the flow test
sometimes measures a planted variable more than a magnitude faint.
"""

import json
import warnings

from sim.observatory import rig as rig_mod
from tests.test_sim_rig import (_args, _high_in_the_south, _measure_at,
                                _needs_node_stack, _start_node_session)


def test_flow_sweep_diagnostic(tmp_path):
    _needs_node_stack()
    args = _args(tmp_path, "--log-level", "INFO")
    rows, bad = [], []
    with rig_mod.Rig(args) as rig:
        s = _start_node_session(rig)
        ra0, dec0 = _high_in_the_south(s.inst.sim.cfg.lat, s.inst.sim.cfg.lon)
        for dra, ddec in [(-0.6, 0), (-0.3, 0), (0.3, 0), (0.6, 0),
                          (-0.45, 10), (0.0, 10), (0.45, 10), (0.15, -8),
                          (-0.15, -8), (0.75, 5)]:
            try:
                res, var, mag_now, diag = _measure_at(s, (ra0 + dra) % 24.0, dec0 + ddec)
            except AssertionError as exc:
                bad.append({"field": (dra, ddec), "error": str(exc)[:3000]})
                continue
            diag["error_mag"] = round(res["magnitude"] - mag_now, 3)
            rows.append(diag)
            if abs(diag["error_mag"]) >= 0.3:
                bad.append(diag)
        summary = [(r["field"], r["error_mag"], r["measured"]["quality_flag"],
                    r["target_offset_arcsec"], r["provenance"]["wcs_source"],
                    r["measured"]["comparison_stars"], r["measured"]["zp_scatter"])
                   for r in rows]
        warnings.warn("SWEEP SUMMARY " + json.dumps(summary, default=str))
        assert not bad, (json.dumps(bad, indent=1, default=str) + "\n"
                         + s.log(200))
