import sys

# The device simulator and the rig need only numpy (the rig's NodeAgents run
# in their own processes); don't pull in the fleet twin (and with it the
# cloud package and its database driver) just to run them.
if len(sys.argv) > 1 and sys.argv[1] == "observatory":
    from sim.observatory.cli import main as observatory_main

    raise SystemExit(observatory_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "rig":
    from sim.observatory.rig import main as rig_main

    raise SystemExit(rig_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "campaign":
    from sim.observatory.campaign import main as campaign_main

    raise SystemExit(campaign_main(sys.argv[2:]))

from sim.cli import main

raise SystemExit(main())
