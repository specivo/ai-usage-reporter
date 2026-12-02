"""A refused API key (401/403): the records wait in the retry queue and go out once, when the key works again."""

from __future__ import annotations

import shutil
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from ai_usage_reporter import cli
from ai_usage_reporter.pipeline import deliver
from ai_usage_reporter.record import Attribution
from ai_usage_reporter.sinks.specivo import HttpResponse, KeyRefusedError, SpecivoSink
from ai_usage_reporter.state import PENDING, REJECTED, SENT, State
from tests.conftest import INFO, FakeServer, make_record, ok, result_item
from tests.test_cli import env as env  # noqa: F401 - pytest fixture
from tests.test_cli import server as cli_server  # noqa: F401 - pytest fixture

KEY = "spv_refused_key_test"
INACTIVE = HttpResponse(
    403, {}, b'{"errors":[{"code":"on_behalf_of_inactive","message":"the person this agent works for is inactive"}]}'
)
INVALID = HttpResponse(401, {}, b'{"errors":[{"code":"invalid_api_key","message":"unknown key"}]}')


def _sink(server: FakeServer) -> SpecivoSink:
    return SpecivoSink("https://specivo.example.com", KEY, transport=server, sleep=lambda s: None)


def _sent_keys(server: FakeServer) -> Counter[str]:
    return Counter(r["idempotency_key"] for batch in server.posts for r in batch)


@pytest.mark.parametrize("answer", [INACTIVE, INVALID], ids=["403-inactive", "401-invalid"])
def test_refused_records_wait_and_go_once_after_the_logs_are_gone(server: FakeServer, answer: HttpResponse) -> None:
    records = [make_record(i) for i in range(3)]
    with State.in_memory() as state:
        server.refuse = answer
        with pytest.raises(KeyRefusedError) as caught:
            deliver(records, _sink(server), state)
        code = "on_behalf_of_inactive" if answer is INACTIVE else "invalid_api_key"
        assert caught.value.code == code and caught.value.status == answer.status
        assert caught.value.queued == 3
        assert server.refused == 1  # one request, no retry within the run
        assert not server.posts
        for record in records:
            row = state.bucket(record.idempotency_key)
            assert row is not None and (row.status, row.error_code) == (PENDING, code)
            assert row.payload == record.to_wire()

        # The key works again; the tool's logs are gone by now: the queue alone delivers them, once.
        server.refuse = None
        summary = deliver([], _sink(server), state)
        assert summary.retried_from_queue == 3
        assert _sent_keys(server) == Counter({r.idempotency_key: 1 for r in records})
        assert all(state.bucket(r.idempotency_key).status == SENT for r in records)  # type: ignore[union-attr]
        # Nothing waits any more: the next push sends nothing.
        assert deliver([], _sink(server), state).sent == 0
        assert len(server.posts) == 1


def test_repeated_refusals_keep_one_row_per_record(server: FakeServer) -> None:
    records = [make_record(i) for i in range(2)]
    with State.in_memory() as state:
        server.refuse = INACTIVE
        for run in range(4):
            # New usage keeps arriving while the key is refused: it joins the queue, the old rows stay one each.
            batch = [*records, make_record(10 + run)]
            with pytest.raises(KeyRefusedError):
                deliver(batch, _sink(server), state)
        assert state.queue_size()[0] == 2 + 4
        assert state.status_counts() == {PENDING: 6}
        server.refuse = None
        deliver(records, _sink(server), state)
        sent = _sent_keys(server)
        assert len(sent) == 6 and set(sent.values()) == {1}


def test_a_refusal_in_the_middle_keeps_what_the_server_took(server: FakeServer) -> None:
    server.info = {**INFO, "max_records": 2}
    server.responders = [ok, lambda records: INVALID]
    records = [make_record(i) for i in range(5)]
    with State.in_memory() as state:
        with pytest.raises(KeyRefusedError) as caught:
            deliver(records, _sink(server), state)
        assert len(server.posts) == 2  # the third batch was never tried
        assert caught.value.queued == 3
        first = [r.idempotency_key for r in records[:2]]
        assert all(state.bucket(k).status == SENT for k in first)  # type: ignore[union-attr]
        rest = [r.idempotency_key for r in records[2:]]
        assert all(state.bucket(k).error_code == "invalid_api_key" for k in rest)  # type: ignore[union-attr]

        deliver([], _sink(server), state)
        sent = _sent_keys(server)
        # The refused batch was posted once and refused; each record was stored exactly once.
        assert all(sent[k] == 1 for k in first)
        assert all(sent[r.idempotency_key] == 2 for r in records[2:4])
        assert sent[records[4].idempotency_key] == 1
        assert state.status_counts() == {SENT: 5}


def test_a_refused_conflict_resend_stays_pending(server: FakeServer) -> None:
    def conflict(records: list[dict[str, Any]]) -> HttpResponse:
        return ok(
            records,
            lambda i, r: result_item(
                i, r["idempotency_key"], "rejected", error={"code": "attribution_conflict", "message": "m"}
            ),
        )

    server.responders = [conflict, lambda records: INACTIVE]
    record = make_record(attribution=Attribution(project_key="ACME"))
    with State.in_memory() as state:
        with pytest.raises(KeyRefusedError):
            deliver([record], _sink(server), state)
        row = state.bucket(record.idempotency_key)
        assert row is not None and (row.status, row.error_code) == (PENDING, "on_behalf_of_inactive")


def test_the_queue_already_waiting_takes_the_refusal_code(server: FakeServer) -> None:
    server.responders = [lambda records: HttpResponse(503, {}, b"")] * 3
    with State.in_memory() as state:
        old = make_record(1)
        deliver([old], _sink(server), state)
        assert state.bucket(old.idempotency_key).error_code == "server_unavailable"  # type: ignore[union-attr]
        server.refuse = INACTIVE
        with pytest.raises(KeyRefusedError) as caught:
            deliver([make_record(2)], _sink(server), state)
        assert caught.value.queued == 2
        assert state.bucket(old.idempotency_key).error_code == "on_behalf_of_inactive"  # type: ignore[union-attr]


def test_server_errors_and_network_errors_keep_their_behaviour(server: FakeServer) -> None:
    server.responders = [lambda records: HttpResponse(502, {}, b"")] * 3
    with State.in_memory() as state:
        record = make_record()
        summary = deliver([record], _sink(server), state)  # no exception: the run goes on
        assert summary.statuses[PENDING] == 1 and len(server.posts) == 3  # retried with backoff
        assert state.bucket(record.idempotency_key).error_code == "server_unavailable"  # type: ignore[union-attr]

    def offline(method: str, url: str, headers: Any, body: bytes | None) -> HttpResponse:
        if method == "GET":
            return server(method, url, headers, body)
        raise OSError("network is unreachable")

    with State.in_memory() as state:
        sink = SpecivoSink("https://specivo.example.com", KEY, transport=offline, sleep=lambda s: None)
        summary = deliver([record], sink, state)
        assert summary.statuses[PENDING] == 1 and sink.refused is None


def test_after_a_refusal_the_sink_makes_no_more_requests(server: FakeServer) -> None:
    sink = _sink(server)
    server.refuse = INACTIVE
    with pytest.raises(KeyRefusedError):
        sink.send([make_record().to_wire()])
    with pytest.raises(KeyRefusedError):
        sink.send([make_record(1).to_wire()])
    with pytest.raises(KeyRefusedError):
        sink.activity_info()
    assert server.refused == 1


@pytest.mark.parametrize("answer", [INACTIVE, INVALID], ids=["403-inactive", "401-invalid"])
def test_the_message_says_what_to_do_and_never_shows_the_key(server: FakeServer, answer: HttpResponse) -> None:
    server.refuse = answer
    with pytest.raises(KeyRefusedError) as caught:
        _sink(server).info()
    text = str(caught.value)
    assert KEY not in text
    if answer is INACTIVE:
        assert "deactivated or locked" in text and "reassign" in text
    else:
        assert "invalid_api_key" in text and "ai-usage init" in text


def test_push_keeps_the_records_and_exits_2_then_sends_them_once(
    env: dict[str, Path],  # noqa: F811
    cli_server: FakeServer,  # noqa: F811
    fixture_homes: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_server.refuse = INACTIVE
    assert cli.main(["push", "--no-git"]) == 2
    _, err = capsys.readouterr()
    assert "on_behalf_of_inactive" in err and "reassign the agent" in err
    assert "10 usage records wait in the retry queue" in err
    assert "spv_cli_test" not in err
    assert cli.main(["push", "--no-git"]) == 2  # refused again: no duplicate rows
    assert cli_server.refused == 2
    capsys.readouterr()

    assert cli.main(["status"]) == 0
    out, _ = capsys.readouterr()
    assert "failed: the server refused the API key (403 on_behalf_of_inactive)" in out
    assert "retry queue (10)" in out and out.count("on_behalf_of_inactive") >= 10

    # The logs are gone, then the key works again.
    for home in fixture_homes.values():
        shutil.rmtree(home)
        home.mkdir()
    cli_server.refuse = None
    assert cli.main(["push", "--no-git"]) == 0
    sent = _sent_keys(cli_server)
    assert len(sent) == 10 and set(sent.values()) == {1}
    assert cli.main(["push", "--no-git"]) == 0
    assert sum(sent.values()) == sum(len(b) for b in cli_server.posts)


def test_a_long_queue_is_reported(
    env: dict[str, Path],  # noqa: F811
    cli_server: FakeServer,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "QUEUE_WARN_RECORDS", 5)
    cli_server.default = lambda records: HttpResponse(503, {}, b"")
    assert cli.main(["push", "--no-git"]) == 1
    _, err = capsys.readouterr()
    assert "warning: the retry queue holds 10 records" in err
    assert cli.main(["status"]) == 0
    out, _ = capsys.readouterr()
    assert "warning: the retry queue holds 10 records" in out

    monkeypatch.setattr(cli, "QUEUE_WARN_RECORDS", 10)
    assert cli.main(["status"]) == 0
    out, _ = capsys.readouterr()
    assert "warning" not in out


def test_a_refused_agent_log_resend_keeps_the_record_as_built(server: FakeServer) -> None:
    attribution = Attribution(issue_ref="ACME-12", issue_ref_source="agent_log", project_key="ACME")
    record = make_record(attribution=attribution)

    def not_found(records: list[dict[str, Any]]) -> HttpResponse:
        return ok(
            records,
            lambda i, r: result_item(i, r["idempotency_key"], "rejected", error={"code": "not_found", "message": "m"}),
        )

    server.responders = [not_found, lambda records: INACTIVE]
    with State.in_memory() as state:
        with pytest.raises(KeyRefusedError):
            deliver([record], _sink(server), state)
        row = state.bucket(record.idempotency_key)
        assert row is not None and (row.status, row.error_code) == (PENDING, "on_behalf_of_inactive")
        # The copy the refused resend carried, stored under the hash of the record as built.
        assert row.payload["attribution"].get("issue_ref_source") != "agent_log"
        server.refuse = None
        deliver([record], _sink(server), state)
        row = state.bucket(record.idempotency_key)
        assert row is not None and row.status == SENT
        assert deliver([record], _sink(server), state).sent == 0  # no loop through the fallback


def test_a_refused_conflict_resend_keeps_the_stripped_copy(server: FakeServer) -> None:
    def conflict(records: list[dict[str, Any]]) -> HttpResponse:
        return ok(
            records,
            lambda i, r: result_item(
                i, r["idempotency_key"], "rejected", error={"code": "attribution_conflict", "message": "m"}
            ),
        )

    server.responders = [conflict, lambda records: INACTIVE]
    record = make_record(attribution=Attribution(project_key="ACME", git_branch="main"))
    with State.in_memory() as state:
        with pytest.raises(KeyRefusedError):
            deliver([record], _sink(server), state)
        row = state.bucket(record.idempotency_key)
        assert row is not None and row.status == PENDING and row.drop_explicit
        assert row.payload["attribution"] == {"git_branch": "main"}
        server.refuse = None
        deliver([], _sink(server), state)  # logs gone: the stripped copy goes, no conflict round
        assert server.posts[-1][0]["attribution"] == {"git_branch": "main"}
        assert state.bucket(record.idempotency_key).status == SENT  # type: ignore[union-attr]


def test_a_final_rejection_before_the_refusal_stays_final(server: FakeServer) -> None:
    server.info = {**INFO, "max_records": 1}

    def reject(records: list[dict[str, Any]]) -> HttpResponse:
        return ok(
            records,
            lambda i, r: result_item(
                i, r["idempotency_key"], "rejected", error={"code": "key_conflict", "message": "m"}
            ),
        )

    server.responders = [reject, lambda records: INACTIVE]
    first, second = make_record(1), make_record(2)
    with State.in_memory() as state:
        with pytest.raises(KeyRefusedError) as caught:
            deliver([first, second], _sink(server), state)
        assert caught.value.queued == 1
        assert state.bucket(first.idempotency_key).status == REJECTED  # type: ignore[union-attr]
        assert state.bucket(second.idempotency_key).status == PENDING  # type: ignore[union-attr]


def test_a_session_push_leaves_the_queue_of_other_pushes_alone(server: FakeServer) -> None:
    server.responders = [lambda records: HttpResponse(503, {}, b"")] * 3
    with State.in_memory() as state:
        old = make_record(1)
        deliver([old], _sink(server), state)
        server.refuse = INVALID
        with pytest.raises(KeyRefusedError):
            deliver([make_record(2)], _sink(server), state, include_queue=False)
        assert state.bucket(old.idempotency_key).error_code == "server_unavailable"  # type: ignore[union-attr]
        assert state.bucket(make_record(2).idempotency_key).error_code == "invalid_api_key"  # type: ignore[union-attr]
        attempts = state.bucket(make_record(2).idempotency_key).attempts  # type: ignore[union-attr]
        assert attempts == 0  # refused at the server info: nothing was posted


def test_a_refused_push_warns_about_a_long_queue(
    env: dict[str, Path],  # noqa: F811
    cli_server: FakeServer,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "QUEUE_WARN_RECORDS", 5)
    cli_server.refuse = INACTIVE
    assert cli.main(["push", "--no-git"]) == 2
    _, err = capsys.readouterr()
    assert "warning: the retry queue holds 10 records" in err
