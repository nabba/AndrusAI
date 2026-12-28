"""The Signal forwarder passes the owner's "<id> yes/no" to the host bridge."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.test_forwarder_outbox import _load_forwarder

SENDER = "+15550001111"


class FakeResponse:
    def __init__(self, status: str) -> None:
        self._status = status

    def json(self) -> dict[str, str]:
        return {"status": self._status}


@pytest.fixture
def forwarder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The forwarder with a fake bridge and a recorded gateway queue."""
    fw = _load_forwarder()
    secret = tmp_path / "approval_secret"
    secret.write_text("s3cret")
    fw.status, fw.posts, fw.queued = "recorded", [], []

    def post(url: str, **kwargs: Any) -> FakeResponse:
        fw.posts.append((url, kwargs["json"], kwargs["headers"]))
        return FakeResponse(fw.status)

    monkeypatch.setattr(fw, "APPROVAL_SECRET_FILE", str(secret))
    monkeypatch.setattr(fw._bridge_session, "post", post, raising=False)
    monkeypatch.setattr(fw, "_enqueue", lambda kind, payload: fw.queued.append(payload["message"]))
    return fw


def _receive(fw: Any, message: str) -> None:
    fw._process_envelope({"source": "a-uuid", "sourceNumber": SENDER, "timestamp": 1,
                          "dataMessage": {"message": message}})


@pytest.mark.parametrize("message, approved", [
    ("abcd1234 yes", True), (" ABCD1234  Yes. ", True), ("abcd1234 no", False),
])
def test_answer_goes_to_the_bridge_only(forwarder: Any, message: str, approved: bool) -> None:
    _receive(forwarder, message)
    url, body, headers = forwarder.posts[0]
    assert url == "http://127.0.0.1:9100/approval/respond"
    assert body == {"approval_id": "abcd1234", "approved": approved, "sender": SENDER}
    assert headers == {"X-Approval-Secret": "s3cret"}
    assert forwarder.queued == []


@pytest.mark.parametrize("message", [
    "yes", "abcd1234", "abcd1234 yes please", "is abcd1234 yes?", "abcd123 yes", "hello",
])
def test_other_messages_are_untouched(forwarder: Any, message: str) -> None:
    _receive(forwarder, message)
    assert forwarder.posts == [] and forwarder.queued == [message]


def test_answer_the_bridge_does_not_know_goes_to_the_gateway(forwarder: Any) -> None:
    forwarder.status = "unknown_approval_id"
    _receive(forwarder, "abcd1234 yes")
    assert forwarder.queued == ["abcd1234 yes"]


def test_missing_secret_or_bridge_down_loses_nothing(
    forwarder: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(forwarder, "APPROVAL_SECRET_FILE", "/nonexistent/secret")
    _receive(forwarder, "abcd1234 yes")
    assert forwarder.posts == [] and forwarder.queued == ["abcd1234 yes"]
