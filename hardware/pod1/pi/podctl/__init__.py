"""Pod #1 controller for the Raspberry Pi 3B.

The Pi is the pod's brain: it checks the weather and the sky, decides when
the lid should be open, runs the relays, fan and lights, and serves the
control page. The Pico lid guard owns the motor and has the last word on
safety; the Pi can only ask it to open.
"""

__version__ = "0.1.0"
