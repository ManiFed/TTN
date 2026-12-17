"""Pod #1 lid guard (hardware/pod1/pico/lidguard.py), driven against the
simulated motor, lid and switches in hardware/pod1/pi/podctl/sim.py.

These check the safety rules in plain Python. They can't check the Pico's
pins, PIO encoder counting, the real current sensor or the motor: that's the
bench test (hardware/pod1/BENCH_TEST.md).
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hardware", "pod1", "pi"))

from podctl import sim  # noqa: E402


def sensed_current(cfg, amps, driving=True):
    drive = round((cfg.CURRENT_SENSE_OFFSET_V + amps * cfg.CURRENT_SENSE_V_PER_A) * 65535 / 3.3)
    samples = iter([0, 0, 0, drive] * 16)
    return sim.lidguard.sample_motor_current(
        lambda: next(samples), driving, cfg.CURRENT_SENSE_OFFSET_V, cfg.CURRENT_SENSE_V_PER_A)


def make(**cfg):
    p = sim.SimPico(sim.pico_config(**cfg), start_angle=35.0)
    p.from_pi("HB")
    p.run_ms(3000)
    return p


def beat(p, ms, every=2000):
    """Run with the Pi's heartbeat going."""
    done = 0
    while done < ms:
        p.from_pi("HB")
        step = min(every, ms - done)
        p.run_ms(step)
        done += step


def lines(p):
    return p.take_lines()


def open_lid(p):
    p.take_lines()
    p.from_pi("OPEN")
    beat(p, 6000)
    assert p.guard.state == "open", p.guard.status_line(p.now, p.inp)


def test_homes_closed_on_boot():
    p = make()
    assert p.guard.state == "closed"
    assert p.guard.homed
    assert abs(p.world.angle) < 1.0
    assert any("homed" in line for line in lines(p))


def test_opens_and_closes_on_request():
    p = make()
    open_lid(p)
    assert abs(p.world.angle - 150) < 2
    assert p.guard.angle(p.inp.count) == pytest.approx(150, abs=2)
    p.from_pi("CLOSE")
    beat(p, 6000)
    assert p.guard.state == "closed"
    assert abs(p.world.angle) < 1


def test_refuses_open_before_rain_sensor_answers():
    p = sim.SimPico(sim.pico_config(), start_angle=0.0)
    p.world.rg9_alive = False
    p.from_pi("HB")
    p.run_ms(2000)
    p.take_lines()
    p.from_pi("OPEN")
    assert any(line.startswith("ERR OPEN refused") for line in lines(p))


@pytest.mark.parametrize("trouble, reason", [
    ("rain", "rain"),
    ("power", "power-cut"),
    ("button", "button"),
])
def test_closes_on_trouble_and_forgets_open(trouble, reason):
    p = make()
    open_lid(p)
    if trouble == "rain":
        p.world.rain = True
    elif trouble == "power":
        p.world.ac_ok = False
    else:
        p.world.button = True
    beat(p, 6000)
    assert p.guard.state == "closed"
    assert p.guard.close_reason == reason
    assert not p.guard.want_open
    # Trouble over: it stays closed. The Pi must ask again.
    p.world.rain, p.world.ac_ok, p.world.button = False, True, False
    beat(p, 5000)
    assert p.guard.state == "closed"
    p.from_pi("OPEN")
    beat(p, 6000)
    assert p.guard.state == "open"


def test_power_blip_under_a_second_is_ignored():
    p = make()
    open_lid(p)
    p.world.ac_ok = False
    p.run_ms(500)
    p.world.ac_ok = True
    beat(p, 3000)
    assert p.guard.state == "open"


def test_closes_when_rain_sensor_goes_silent():
    p = make(RG9_POLL_MS=5000)
    open_lid(p)
    p.world.rg9_alive = False
    beat(p, 30000)
    assert p.guard.state == "closed"
    assert p.guard.close_reason == "rain-sensor-silent"


@pytest.mark.parametrize("reply", ["R 0 TooCold", "R 0 LensBad", "Emitters 1 2, EmSat"])
def test_degraded_rain_sensor_refuses_open_and_open_jog(reply):
    p = make()
    p.guard.rg9.feed_line(p.now, reply)
    assert "rg9=degraded" in p.guard.status_line(p.now, p.inp)
    assert p.guard.command(p.now, "OPEN") == "ERR OPEN refused: rain-sensor-degraded"
    assert p.guard.command(p.now, "JOG OPEN 300") == "ERR JOG OPEN refused: rain-sensor-degraded"


def test_cold_reply_keeps_open_lid_until_rain_or_existing_safety_close():
    p = make()
    open_lid(p)
    p.guard.rg9.feed_line(p.now, "R 0 TooCold")
    beat(p, 2000)
    assert p.guard.state == "open"
    p.world.rain = True
    beat(p, 5000)
    assert p.guard.state == "closed"
    assert p.guard.close_reason == "rain"


def test_degraded_reply_stops_opening_without_reversing():
    p = make()
    assert p.guard.command(p.now, "OPEN") == "ACK OPEN"
    p.run_ms(300)
    assert p.guard.state == "opening"
    p.guard.rg9.feed_line(p.now, "R 0 TooCold")
    p.run_ms(100)
    assert p.guard.state == "stopped"
    assert not p.guard.want_open and p.guard.duty == 0
    p.guard.rg9.feed_line(p.now, "R 0")
    assert p.guard.command(p.now, "OPEN") == "ACK OPEN"


def test_degraded_zero_does_not_clear_wet_and_optics_fault_survives_plain_reply():
    rg9 = sim.lidguard.RG9Poller(sim.pico_config(), 0)
    rg9.feed_line(1, "R 1")
    rg9.feed_line(2, "R 0 TooCold")
    assert rg9.ok() and rg9.wet() and rg9.status() == "degraded"
    rg9.feed_line(3, "LensBad")
    rg9.feed_line(4, "R 0")
    assert rg9.wet() and rg9.status() == "degraded"
    rg9.feed_line(5, "Reset N")
    rg9.feed_line(6, "R 0")
    assert not rg9.wet() and rg9.status() == "ok:0"


def test_closes_when_pi_goes_silent():
    p = make()
    open_lid(p)
    p.run_ms(50000)
    assert p.guard.state == "open"
    p.run_ms(20000)
    assert p.guard.state == "closed"
    assert p.guard.close_reason == "pi-silent"


def test_opening_jam_locks_out_and_closes():
    p = make()
    p.world.jam_at = 60.0
    p.from_pi("OPEN")
    beat(p, 8000)
    assert p.guard.lockout
    assert p.guard.state == "closed"
    p.take_lines()
    p.from_pi("OPEN")
    assert any("refused" in line for line in lines(p))
    p.world.jam_at = None
    p.from_pi("CLEAR")
    beat(p, 4000)
    assert p.guard.state == "closed" and not p.guard.lockout
    p.from_pi("OPEN")
    beat(p, 6000)
    assert p.guard.state == "open"


def test_current_sense_rejects_brake_samples_and_subtracts_drive_offset():
    cfg = sim.pico_config()
    assert sensed_current(cfg, 4.2) == pytest.approx(4.2, abs=0.01)
    assert sensed_current(cfg, 0.0) == pytest.approx(0.0, abs=0.01)
    assert sensed_current(cfg, 4.2, driving=False) == 0.0


def test_sustained_drive_current_trips_while_encoder_is_still_moving(monkeypatch):
    p = make()
    step = p.world.step
    drive_amps = 4.2

    def step_with_sensed_current(dt_s, duty, direction, awake):
        step(dt_s, duty, direction, awake)
        p.world.amps = sensed_current(p.cfg, drive_amps, awake and direction > 0 and duty > 0)

    monkeypatch.setattr(p.world, "step", step_with_sensed_current)
    p.from_pi("OPEN")
    beat(p, p.cfg.START_GRACE_MS + p.cfg.JAM_MS // 2)
    assert p.guard.state == "opening"
    drive_amps = 3.8
    beat(p, p.cfg.JAM_MS)
    assert p.guard.state == "opening"
    drive_amps = 4.2
    beat(p, p.cfg.JAM_MS + 30)
    assert "current 4.2 A" in p.guard.lockout


def test_closing_jam_retries_once_then_faults():
    p = make()
    open_lid(p)
    p.world.jam_close_at = 80.0
    p.from_pi("CLOSE")
    beat(p, 12000)
    assert p.guard.state == "fault"
    assert "twice" in p.guard.fault
    p.take_lines()
    p.from_pi("OPEN")
    assert any("refused" in line for line in lines(p))
    assert p.inp.amps == 0 or p.guard.state == "fault"


def test_closing_jam_that_clears_is_retried():
    p = make()
    open_lid(p)
    p.world.jam_close_at = 80.0
    p.from_pi("CLOSE")
    beat(p, 1500)
    p.world.jam_close_at = None
    beat(p, 6000)
    assert p.guard.state == "closed"
    assert not p.guard.fault


def test_closing_jam_during_rain_keeps_its_retry_delay():
    p = make()
    open_lid(p)
    p.world.jam_close_at = 80.0
    p.world.rain = True
    beat(p, 1500)
    assert p.guard.state == "stopped"
    assert p.guard.retry_at is not None
    assert not p.guard.fault
    p.world.jam_close_at = None
    beat(p, 6000)
    assert p.guard.state == "closed"
    assert not p.guard.fault


def test_open_refused_while_close_retry_pending():
    p = make()
    open_lid(p)
    p.world.jam_close_at = 80.0
    p.from_pi("CLOSE")
    beat(p, 1800)
    assert p.guard.retry_at is not None
    p.take_lines()
    p.from_pi("OPEN")
    assert any("still closing" in line for line in lines(p))


def test_both_switches_pressed_is_a_fault():
    p = make()
    open_lid(p)
    p.world.broken_wire = "closed"
    beat(p, 1000)
    assert p.guard.state == "fault"
    assert "both limit switches" in p.guard.fault


def test_open_switch_never_pressed_overshoot_locks_out():
    p = make()
    p.world.broken_wire = None
    # Open switch "missing": move the lid's end stop past where it should trip.
    p.world.open_sw = lambda: False
    p.from_pi("OPEN")
    beat(p, 10000)
    assert p.guard.lockout or p.guard.fault
    assert p.world.angle < 170


def test_encoder_backwards_is_a_fault():
    p = sim.SimPico(sim.pico_config(), start_angle=35.0)
    p.world.encoder_backwards = True
    p.from_pi("HB")
    beat(p, 5000)
    assert p.guard.state == "fault"


def test_stop_then_close_moves_a_stopped_lid():
    p = make()
    p.from_pi("OPEN")
    beat(p, 1000)
    p.from_pi("STOP")
    beat(p, 1000)
    assert p.guard.state == "stopped"
    held = p.world.angle
    beat(p, 2000)
    assert p.world.angle == pytest.approx(held, abs=0.5)
    p.from_pi("CLOSE")
    beat(p, 6000)
    assert p.guard.state == "closed"


def test_stop_holds_fully_open_lid_until_safety_close():
    p = make()
    open_lid(p)
    p.from_pi("STOP")
    beat(p, 1000)
    assert p.guard.state == "stopped"
    assert p.world.open_sw()
    p.world.rain = True
    beat(p, 6000)
    assert p.guard.state == "closed"


def test_long_stop_does_not_delay_safety_close_at_tick_rollover(monkeypatch):
    lg = sim.lidguard
    period = 1 << 16
    monkeypatch.setattr(lg, "ticks_add", lambda t, ms: (t + ms) % period)
    monkeypatch.setattr(lg, "ticks_diff",
                        lambda a, b: (a - b + period // 2) % period - period // 2)
    p = make(RG9_POLL_MS=10000, HEARTBEAT_TIMEOUT_MS=10000)
    p.from_pi("OPEN")
    beat(p, 400)
    assert p.guard.direction == 1
    p.from_pi("STOP")
    beat(p, 40000)
    assert p.guard.state == "stopped"
    assert not p.guard._last_reasons
    p.world.button = True
    beat(p, 100)
    assert p.guard.state == "closing"
    assert p.guard.close_reason == "button"
    assert p.guard.direction == -1


def test_press_is_validated():
    p = make()
    p.take_lines()
    p.from_pi("PRESS 800")
    p.from_pi("PRESS 99999")
    p.from_pi("PRESS")
    out = lines(p)
    assert "ACK PRESS 800" in out
    assert sum(1 for line in out if line.startswith("ERR PRESS")) == 2
    assert p.presses == [800]


def test_status_line_round_trips():
    from podctl.link import parse_status
    p = make()
    p.world.rain = True
    beat(p, 1000)
    st = parse_status(p.guard.status_line(p.now, p.inp))
    assert st["lid"] == "closed"
    assert "rain" in st["reasons"]
    assert st["rain"] == 1 and st["homed"] == 1
    assert st["why"] == "rain"


def test_ticks_diff_wraps():
    lg = sim.lidguard
    if hasattr(lg, "ticks_diff") and lg.ticks_diff.__module__ == lg.__name__:
        assert lg.ticks_diff(5, 3) == 2


def test_rg9_poll_deadlines_wrap(monkeypatch):
    lg = sim.lidguard
    period = 1 << 30

    def diff(a, b):
        assert 0 <= a < period and 0 <= b < period
        return (a - b + period // 2) % period - period // 2

    monkeypatch.setattr(lg, "ticks_diff", diff)
    monkeypatch.setattr(lg, "ticks_add", lambda t, ms: (t + ms) % period)
    cfg = sim.pico_config()
    poller = lg.RG9Poller(cfg, period - 1000)
    assert poller.tick(period - 1) is None
    assert poller.tick(1000) == b"P\nR\n"
    assert poller.feed_line(1000, "R 0")
    assert poller.tick(1000 + cfg.RG9_POLL_MS) == b"R\n"

    poller = lg.RG9Poller(cfg, period - 3000)
    assert poller.tick(period - 1000) == b"P\nR\n"
    assert poller.feed_line(period - 1000, "R 0 TooCold")
    assert poller.status() == "degraded"
    assert poller.tick(cfg.RG9_POLL_MS - 1001) is None
    assert poller.tick(cfg.RG9_POLL_MS - 1000) == b"R\n"


WORM = dict(LID_GEAR_RATIO=28, MAX_DUTY=0.6, APPROACH_DUTY=0.2, HOME_DUTY=0.3)


def test_worm_drive_settings_open_close_and_home_in_time():
    p = sim.SimPico(sim.pico_config(**WORM), start_angle=150.0)
    p.from_pi("HB")
    beat(p, 50000)
    assert p.guard.state == "closed" and p.guard.homed
    p.from_pi("OPEN")
    beat(p, 25000)
    assert p.guard.state == "open"
    p.from_pi("CLOSE")
    beat(p, 25000)
    assert p.guard.state == "closed"


def test_worm_drive_jam_caught_by_current():
    p = sim.SimPico(sim.pico_config(**WORM), start_angle=0.0)
    p.from_pi("HB")
    beat(p, 3000)
    p.world.jam_at = 70.0
    p.take_lines()
    p.from_pi("OPEN")
    beat(p, 30000)
    out = " ".join(p.take_lines())
    assert "current" in out
    assert p.guard.lockout
    assert p.guard.state == "closed"


def test_jog_runs_briefly_reports_counts_and_needs_homing_after():
    p = make()
    p.take_lines()
    p.from_pi("JOG OPEN 300")
    beat(p, 1000)
    out = lines(p)
    assert "ACK JOG OPEN 300" in out
    jog = [line for line in out if "jog open" in line]
    assert jog and "+" in jog[0]
    assert p.guard.state == "stopped" and not p.guard.homed
    p.from_pi("OPEN")
    assert any("not homed" in line for line in lines(p))
    p.from_pi("CLEAR")
    beat(p, 4000)
    assert p.guard.state == "closed" and p.guard.homed


def test_jog_stops_at_switch_and_refuses_bad_input():
    p = make()
    p.take_lines()
    p.from_pi("JOG CLOSE 1000")
    beat(p, 1500)
    assert any("stopped by switch pressed" in line for line in lines(p))
    p.from_pi("JOG SIDEWAYS 100")
    p.from_pi("JOG OPEN 99999")
    assert sum(1 for line in lines(p) if line.startswith("ERR JOG")) == 2
    p.world.rain = True
    beat(p, 1000)
    p.take_lines()
    p.from_pi("JOG OPEN 200")
    assert any("JOG OPEN refused" in line for line in lines(p))


@pytest.mark.parametrize("command", ["STOP", "CLOSE"])
def test_command_cancels_opening_jog(command):
    p = make()
    p.from_pi("JOG OPEN 2000")
    beat(p, 100)
    assert p.guard.state == "jogging" and p.guard.direction == 1
    p.from_pi(command)
    p.tick()
    assert p.guard.duty == 0
    beat(p, 5000)
    if command == "CLOSE":
        assert p.guard.state == "closed"
    else:
        assert p.guard.state == "stopped"


def test_missed_open_switch_pauses_before_reversing():
    p = make(OPEN_ANGLE_DEG=120, OVERSHOOT_DEG=5)
    p.world.open_sw = lambda: False
    p.from_pi("OPEN")
    while p.guard.state in ("closed", "opening") and p.now < 8000:
        p.tick()
    assert p.guard.lockout == "open switch not seen"
    assert p.guard.state == "closing"
    for _ in range((p.cfg.REVERSE_PAUSE_MS - 1) // 10):
        p.tick()
        assert p.guard.duty == 0
    p.tick()
    assert p.guard.direction == -1


def test_motor_and_encoder_both_backwards_is_caught_at_the_far_switch():
    # Both wrong looks "right" to the encoder check; the open switch catches it.
    p = sim.SimPico(sim.pico_config(), start_angle=35.0)
    p.world.motor_backwards = True
    p.world.encoder_backwards = True
    p.from_pi("HB")
    beat(p, 5000)
    assert p.guard.state == "fault"
    assert "flip OPEN_DIR_PIN_HIGH" in p.guard.fault
    assert p.world.angle < 162


def test_motor_backwards_alone_is_a_fault():
    p = sim.SimPico(sim.pico_config(), start_angle=35.0)
    p.world.motor_backwards = True
    p.from_pi("HB")
    beat(p, 5000)
    assert p.guard.state == "fault"
