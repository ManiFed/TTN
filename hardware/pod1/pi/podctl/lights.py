"""What the LED strip shows in each state.

  starting / homing   blue, breathing
  closed              dim amber
  moving              white sweep
  open, observing     dark (or very dim red if leds.dark_while_observing is off)
  open, paused        dim purple
  closing for rain    blue blink
  power cut           orange blink
  fault or lockout    red blink
  demo (NEAF)         cyan sweep around the rim
"""

import math

COLORS = {
    "blue": (0, 60, 255),
    "amber": (255, 120, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "purple": (120, 0, 200),
    "orange": (255, 60, 0),
    "cyan": (0, 220, 255),
    "dimred": (40, 0, 0),
}


def _scale(rgb, k):
    return tuple(int(c * k) for c in rgb)


def _sweep(n, t, color, speed=0.8, width=8):
    head = (t * speed * n) % n
    frame = []
    for i in range(n):
        dist = (head - i) % n
        k = max(0.0, 1.0 - dist / width) if dist < width else 0.04
        frame.append(_scale(color, k))
    return frame


def scene(pod_state):
    """Pick a scene name from the controller's summary."""
    lid = pod_state.get("lid")
    if pod_state.get("demo"):
        return "demo"
    if pod_state.get("fault") or pod_state.get("lockout"):
        return "fault"
    reasons = pod_state.get("reasons", [])
    if lid in ("closing", "opening", "homing") and "power-cut" in reasons:
        return "power"
    if lid in ("closing",) and "rain" in reasons:
        return "rain"
    if lid in (None, "homing"):
        return "starting"
    if lid in ("opening", "closing"):
        return "moving"
    if "power-cut" in reasons:
        return "power"
    if lid == "open":
        return "paused" if pod_state.get("paused") else "observing"
    return "closed"


def frame(name, n, t, dark_while_observing=True):
    if name == "starting":
        k = 0.15 + 0.35 * (0.5 + 0.5 * math.sin(t * 2.0))
        return [_scale(COLORS["blue"], k)] * n
    if name == "closed":
        return [_scale(COLORS["amber"], 0.25)] * n
    if name == "moving":
        return _sweep(n, t, COLORS["white"], speed=1.2)
    if name == "observing":
        return [(0, 0, 0)] * n if dark_while_observing else [COLORS["dimred"]] * n
    if name == "paused":
        return [_scale(COLORS["purple"], 0.2)] * n
    if name in ("rain", "power", "fault"):
        color = {"rain": "blue", "power": "orange", "fault": "red"}[name]
        on = int(t * 2) % 2 == 0
        return [_scale(COLORS[color], 0.8 if on else 0.05)] * n
    if name == "demo":
        return _sweep(n, t, COLORS["cyan"], speed=0.5, width=n // 3 or 1)
    return [(0, 0, 0)] * n


def limit(frame_rgb, brightness):
    return [_scale(c, brightness) for c in frame_rgb]
