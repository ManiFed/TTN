# ruff: noqa: F821  (the PIO assembler names come from rp2.asm_pio)
# Quadrature encoder counter for the goBILDA 5203 (channel A on GP6, B on GP7).
#
# Counts every rising and falling edge of channel A, and reads channel B to
# tell the direction. That is half the motor's full 1,425 counts per output
# turn, which is still far finer than the lid needs.
#
# "pio" mode does the counting in one of the Pico's PIO state machines, so no
# edge is missed even while Python is busy. "irq" mode counts in a pin
# interrupt instead; it's the fallback if PIO misbehaves on the bench.

from machine import Pin
import rp2


@rp2.asm_pio()
def _quad_x2():
    # in_base = channel A, jmp_pin = channel B. X holds the count.
    # Adding one is done as X = ~(~X - 1), since PIO can only decrement.
    label("top")
    wait(1, pin, 0)                 # A rises
    jmp(pin, "rise_b_high")
    mov(x, invert(x))               # A rose with B low: +1
    jmp(x_dec, "inc_a")
    label("inc_a")
    mov(x, invert(x))
    jmp("fall")
    label("rise_b_high")            # A rose with B high: -1
    jmp(x_dec, "fall")
    label("fall")
    wait(0, pin, 0)                 # A falls
    jmp(pin, "fall_b_high")
    jmp(x_dec, "top")               # A fell with B low: -1
    jmp("top")
    label("fall_b_high")            # A fell with B high: +1
    mov(x, invert(x))
    jmp(x_dec, "inc_b")
    label("inc_b")
    mov(x, invert(x))


def _signed(v):
    return v - (1 << 32) if v & 0x80000000 else v


class PioEncoder:
    def __init__(self, pin_a=6, pin_b=7, sm_id=0):
        self.a = Pin(pin_a, Pin.IN, Pin.PULL_UP)
        self.b = Pin(pin_b, Pin.IN, Pin.PULL_UP)
        self.sm = rp2.StateMachine(sm_id, _quad_x2, freq=10_000_000,
                                   in_base=self.a, jmp_pin=self.b)
        self.sm.exec("set(x, 0)")
        self.sm.active(1)
        self._last = 0

    def _read_once(self):
        self.sm.exec("in_(x, 32)")
        self.sm.exec("push(noblock)")
        return _signed(self.sm.get())

    def raw(self):
        # A read can land between the two halves of a "+1"; two reads that
        # agree can't, so read until two in a row match.
        a = self._read_once()
        for _ in range(4):
            b = self._read_once()
            if a == b:
                self._last = a
                return a
            a = b
        return self._last


class IrqEncoder:
    def __init__(self, pin_a=6, pin_b=7):
        self.a = Pin(pin_a, Pin.IN, Pin.PULL_UP)
        self.b = Pin(pin_b, Pin.IN, Pin.PULL_UP)
        self.count = 0
        self.a.irq(self._edge, Pin.IRQ_RISING | Pin.IRQ_FALLING, hard=True)

    def _edge(self, pin):
        # Same rule as the PIO program: A and B equal after the edge = -1.
        if self.a.value() == self.b.value():
            self.count -= 1
        else:
            self.count += 1

    def raw(self):
        return self.count


def make(mode):
    if mode == "irq":
        return IrqEncoder()
    return PioEncoder()
