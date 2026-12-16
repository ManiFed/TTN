"""Offline tests for the original two-shell demo pod."""

from hardware.pod import pod_controller


def test_optional_sky_sensor_io_failure_does_not_break_status():
    class UnavailableSensor:
        @property
        def object_temperature(self):
            raise OSError("sensor disconnected")

    pod = pod_controller.Pod(hardware=False)
    pod.hw = True
    pod.is_wet = lambda: False
    pod.mlx = UnavailableSensor()

    assert pod.status() == {
        "state": "closed", "moving": None, "wet": False,
        "sky_c": None, "ambient_c": None, "clear": None,
    }


def test_cycle_test_closes_promptly_when_rain_starts_during_open_dwell(
        monkeypatch, tmp_path, capsys):
    class CyclePod:
        state = "closed"

        def move(self, target):
            self.state = target
            moves.append((target, now))

        def is_wet(self):
            return now >= 0.4

        def sky_reading(self):
            return {"sky_c": None, "ambient_c": None}

    def sleep(seconds):
        nonlocal now
        now += seconds

    moves = []
    now = 0.0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pod_controller.time, "monotonic", lambda: now)
    monkeypatch.setattr(pod_controller.time, "sleep", sleep)
    pod_controller.cycle_test(CyclePod(), 2, pause_s=5)

    assert moves == [("open", 0.0), ("closed", 0.4)]
    assert "rain sensor wet: closing and stopping" in capsys.readouterr().out
