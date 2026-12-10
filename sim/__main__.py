import sys

# The device simulator needs only numpy; don't pull in the fleet twin (and
# with it the cloud package and its database driver) just to run it.
if len(sys.argv) > 1 and sys.argv[1] == "observatory":
    from sim.observatory.cli import main as observatory_main

    raise SystemExit(observatory_main(sys.argv[2:]))

from sim.cli import main

raise SystemExit(main())
