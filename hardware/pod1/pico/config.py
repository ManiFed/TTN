# Pod #1 lid guard settings (Raspberry Pi Pico 2, MicroPython).
#
# Every number the bench test may need to change lives here. Change one,
# save the file to the Pico, and press the Pico's reset (or unplug and
# replug it). Nothing else needs editing for the bench build.

# ---------------------------------------------------------------- gearing --
# The goBILDA 5203 (50.9:1) gives 1,425.1 encoder counts per turn of its
# output shaft when every edge of both channels is counted. The guard counts
# the edges of channel A only, which is half that.
ENCODER_COUNTS_PER_MOTOR_OUTPUT_REV = 1425.1 / 2

# Turns of the motor's output shaft per turn of the lid hinge.
#   1  = bench tester: a flag straight on the motor shaft, no worm drive
#   28 = goBILDA 28:1 Super-Duty Worm Drive on the real lid
LID_GEAR_RATIO = 1

# How far the lid opens, in degrees from closed. The open limit switch is the
# real end point; this number only tells the guard when to slow down and
# when a missed switch has gone on too long.
OPEN_ANGLE_DEG = 150

# --------------------------------------------------------------- direction --
# If the bench test shows "Open" turning the wrong way, flip OPEN_DIR_PIN_HIGH.
# If the encoder counts go DOWN while opening, flip ENCODER_SIGN.
OPEN_DIR_PIN_HIGH = True
ENCODER_SIGN = 1

# ------------------------------------------------------------------ speeds --
# Duty cycle, 0.0 to 1.0, of the 13.8 V supply sent to the motor.
# Bench (no worm drive): keep these low. 0.2 still spins the flag at about
# 25 rpm, so 150 degrees takes about a second.
# With the worm drive, start from MAX_DUTY 0.6, APPROACH_DUTY 0.2 and
# HOME_DUTY 0.3 (about 15 s to open 150 degrees, and homing from wide open
# fits inside HOME_TIMEOUT_MS). The simulator test checks these numbers.
MAX_DUTY = 0.20
APPROACH_DUTY = 0.10      # used in the last APPROACH_DEG before each end
HOME_DUTY = 0.10          # used while homing after a restart
APPROACH_DEG = 20
RAMP_MS = 500             # time to ramp from stopped to full speed
REVERSE_PAUSE_MS = 200    # motor off this long before changing direction

# ------------------------------------------------------------ jam and limits --
JAM_AMPS = 4.0            # above this for JAM_MS = jam
JAM_MS = 330
STALL_MS = 600            # no encoder counts for this long while driving = jam
START_GRACE_MS = 400      # ignore jam and stall checks right after a start
OVERSHOOT_DEG = 15        # this far past an end without its switch = stop
MOVE_TIMEOUT_MS = 30000   # a single open or close may not take longer
HOME_TIMEOUT_MS = 60000   # homing may not take longer
RETRY_DELAY_MS = 2000     # wait before the one retry after a closing jam
WRONG_WAY_COUNTS = 40     # counts the wrong way that mean the encoder is reversed

# G2 18v17 CS is low while braking, not a valid zero-current calibration.
# Use Pololu's nominal drive-mode offset unless measured with PWM high
# and the motor disconnected. Set the hardware current limit at VREF.
CURRENT_SENSE_OFFSET_V = 0.050
CURRENT_SENSE_V_PER_A = 0.020

# -------------------------------------------------------------- safety inputs --
HEARTBEAT_TIMEOUT_MS = 60000   # Pi silent this long = close
AC_DEBOUNCE_MS = 1000          # power must be gone this long before closing
RAIN_DEBOUNCE_MS = 200
BUTTON_DEBOUNCE_MS = 50

# The DRC-100A's "AC OK" contact. The plan wires it to ground with the Pico's
# pull-up, so a closed contact reads 0. If the bench test shows it reads 1
# with the wall power ON, set this to False.
AC_OK_READS_LOW = True

# ----------------------------------------------------------------- RG-9 --
RG9_BAUD = 9600
RG9_POLL_MS = 60000       # ask the rain sensor for its status this often
RG9_REPLY_MS = 3000       # it must answer within this
RG9_RETRY_MS = 5000       # one quick retry after a missed answer
RG9_MISSES_DEAD = 2       # missed answers in a row that count as "rain"

# ----------------------------------------------------------------- servo --
# MG90D on GP15 pressing the Seestar's power button. Find these two angles
# on the bench with the servo taped beside the button.
SERVO_REST_DEG = 20
SERVO_PRESS_DEG = 70
SERVO_MAX_PRESS_MS = 5000

# ---------------------------------------------------------------- serial --
PI_BAUD = 115200
STATUS_EVERY_MS = 500

# ----------------------------------------------------------------- other --
# "pio" counts the encoder in the Pico's PIO hardware. "irq" counts it with
# a pin interrupt instead; use it if the bench test shows the PIO count
# misbehaving.
ENCODER_MODE = "pio"

# The watchdog restarts the Pico within a second if the program hangs.
# To edit files without it restarting the board under you, hold the manual
# close button while plugging the Pico in: it starts in maintenance mode
# with the motor driver asleep and no watchdog.
USE_WATCHDOG = True
WATCHDOG_MS = 1000
