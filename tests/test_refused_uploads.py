"""One upload the cloud will never take must not hold back the rest."""

import json

import pytest

from src import cloud_communicator as cc
from src.durable_outbox import DurableOutbox


class _Node:
    """The queue-flushing parts of CloudCommunicator over a real outbox."""

    def __init__(self, tmp_path, respond):
        self.comm = cc.CloudCommunicator.__new__(cc.CloudCommunicator)
        self.comm._outbox = DurableOutbox(tmp_path / "outbox.db")
        self.comm._queue_lock = __import__("threading").RLock()
        self.comm.status = {}
        self.comm._mirror_legacy_queues = lambda: None
        self.sent = []

        def post(path, payload, auth=True):
            name = payload["measurement"]["target_name"]
            self.sent.append(name)
            return respond(name)

        self.comm._post = post

    def queue(self, *names):
        for name in names:
            self.comm._outbox.enqueue(
                "measurement", {"measurement": {"target_name": name}}, priority=100)


def _refuse_bad(how):
    def respond(name):
        if name != "bad":
            return {"ok": True}
        if how == "status":
            raise cc.CloudRejected("HTTP 400")
        return {"ok": False, "rejected": True, "error": "bounds"}
    return respond


@pytest.mark.parametrize("how", ["status", "body"])
def test_a_refused_measurement_is_set_aside_and_the_rest_are_sent(tmp_path, how):
    node = _Node(tmp_path, _refuse_bad(how))
    node.queue("bad", "one", "two")

    node.comm._flush_queue()

    assert node.sent == ["bad", "one", "two"]
    assert node.comm._outbox.count("measurement") == 0
    assert node.comm._outbox.count("measurement_refused") == 1


def test_an_outage_still_keeps_everything_queued(tmp_path):
    def down(name):
        raise RuntimeError("HTTP 503")

    node = _Node(tmp_path, down)
    node.queue("one", "two")

    node.comm._flush_queue()

    assert node.sent == ["one"]
    assert node.comm._outbox.count("measurement") == 2


@pytest.mark.parametrize("status,refused", [(400, True), (422, True), (413, True),
                                            (401, False), (429, False), (503, False)])
def test_only_payload_statuses_count_as_refusal(status, refused):
    class Resp:
        status_code, text = status, "x"

    with pytest.raises(RuntimeError) as err:
        cc._check_upload_response(Resp())
    assert isinstance(err.value, cc.CloudRejected) is refused
