"""What the bot sends to Sentry: each command as a segment span, errors with the IDs, logs, and nothing else."""

import json
import logging
from collections.abc import Iterator
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.scope import Scope
from sentry_sdk.traces import NoOpSpan
from sentry_sdk.transport import Transport

from utils.bots.context import CustomContext
from utils.reporting import init_sentry

type Sent = list[tuple[str, Any]]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sent]:
    """Start reporting as the bot does, tracing every command, into a list instead of over the network."""
    items: Sent = []

    class Capture(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            for item in envelope.items:
                payload = item.payload.json
                if payload is None:
                    payload = json.loads(item.payload.get_bytes())
                items.append((str(item.type), payload))

        def flush(self, timeout: float, callback: Any = None) -> None:
            pass

        def kill(self) -> None:
            pass

    monkeypatch.setattr(sentry_sdk, "init", partial(sentry_sdk.init, transport=Capture))
    init_sentry(
        {"PEPPERCORD_SENTRY_DSN": "https://key@o0.ingest.sentry.io/1"}, debug=True
    )
    with sentry_sdk.isolation_scope():
        yield items
    monkeypatch.undo()
    sentry_sdk.init()  # no DSN: reporting is off again for the rest of the session


def spans(sent: Sent, op: str) -> list[dict[str, Any]]:
    """The spans of one operation. The SDK also times subprocesses, such as git processes GitPython leaves behind."""
    return [
        span
        for kind, payload in sent
        if kind == "span"
        for span in payload["items"]
        if span["attributes"].get("sentry.op", {}).get("value") == op
    ]


def events(sent: Sent) -> list[dict[str, Any]]:
    return [payload for kind, payload in sent if kind == "event"]


def make_context(*, command_failed: bool = False) -> CustomContext:
    """A context for the command `play`, run by the user 123 in a DM, without Discord behind it."""
    return CustomContext(
        message=cast(
            Any,
            SimpleNamespace(_state=None, guild=None, author=SimpleNamespace(id=123)),
        ),
        bot=cast(Any, None),
        view=cast(Any, None),
        command=cast(Any, SimpleNamespace(qualified_name="play", cog=None)),
        command_failed=command_failed,
    )


@pytest.mark.parametrize(("failed", "status"), [(False, "ok"), (True, "error")])
def test_a_command_is_one_segment_span_marked_by_how_it_went(
    sent: Sent, failed: bool, status: str
) -> None:
    ctx = make_context(command_failed=failed)

    ctx.start_sentry_transaction()
    ctx.finish_sentry_transaction()
    ctx.finish_sentry_transaction()  # a failed prefix command reaches both after_invoke and command_error
    sentry_sdk.flush()

    [span] = spans(sent, "discord.command")
    assert span["name"] == "play"
    assert span["status"] == status
    # What describes the invocation rides along as attributes, which is where spans read it. The user's ID doesn't.
    assert span["attributes"]["command"]["value"] == "play"
    assert span["attributes"]["invocation"]["value"] == "prefix"
    assert "user.id" not in span["attributes"]


def test_an_error_carries_the_ids_and_its_trace_and_no_local_variables(
    sent: Sent,
) -> None:
    ctx = make_context()
    ctx.start_sentry_transaction()
    what_a_user_typed = "what-a-user-typed"
    try:
        raise ValueError(len(what_a_user_typed))
    except ValueError as error:
        assert ctx.report_error(error) is not None
    ctx.finish_sentry_transaction()
    sentry_sdk.flush()

    [event] = events(sent)
    [span] = spans(sent, "discord.command")
    assert event["user"] == {"id": "123"}
    assert event["tags"]["command"] == "play"
    assert event["contexts"]["trace"]["trace_id"] == span["trace_id"]
    assert event["contexts"]["trace"]["span_id"] == span["span_id"]
    # The source lines around a frame are code, which is public. The variables in it would be what users typed.
    frames = [
        frame
        for exception in event["exception"]["values"]
        for frame in exception["stacktrace"]["frames"]
    ]
    assert frames and not any("vars" in frame for frame in frames)


def test_logged_errors_become_events_and_logs_become_sentry_logs(sent: Sent) -> None:
    logger = logging.getLogger("tests.reporting")
    # As the bot's logging is. At the default level, the INFO record never reaches the SDK.
    logger.setLevel(logging.INFO)

    logger.info("started")
    logger.error("it broke")
    sentry_sdk.flush()

    assert [event["logentry"]["message"] for event in events(sent)] == ["it broke"]
    logs = [
        entry["body"]
        for kind, payload in sent
        if kind == "log"
        for entry in payload["items"]
    ]
    assert logs == ["started", "it broke"]


def test_health_probes_are_not_traced(sent: Sent) -> None:
    # What the aiohttp integration does for each request it serves, and the health endpoint is the only one.
    Scope.set_custom_sampling_context({"aiohttp_request": object()})

    span = sentry_sdk.start_span(
        name="generic AIOHTTP request",
        attributes={"sentry.op": "http.server"},
        parent_span=None,
    )
    span.end()
    sentry_sdk.flush()

    assert isinstance(span, NoOpSpan)
    assert spans(sent, "http.server") == []
