"""Thread time, parent and usage on work activity records, the background header, and their privacy."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from ai_usage_reporter import cli
from ai_usage_reporter.activity_record import (
    ACTIVITY_OPTIONAL_FIELDS,
    MAX_MODELS,
    ActivityRecord,
    ModelUsage,
    gate_activity_fields,
    thread_hash,
)
from ai_usage_reporter.adapters import DiscoveryContext, Registry
from ai_usage_reporter.adapters.claude_code import ClaudeCodeAdapter
from ai_usage_reporter.adapters.codex import CodexAdapter
from ai_usage_reporter.config import Config, parse_config
from ai_usage_reporter.enrich import GitInfo
from ai_usage_reporter.model import TOOL_END, ThreadEvent, TokenCounts
from ai_usage_reporter.pipeline import (
    ACTIVITY_SUPPORTED_META,
    Collected,
    activity_known_fields,
    apportion,
    collect,
    deliver,
    deliver_activity,
    payload_hash,
    superseded_activity,
    thread_parents,
)
from ai_usage_reporter.sinks.json_sink import JsonSink
from ai_usage_reporter.state import SENT, State
from ai_usage_reporter.testing import (
    ACTIVITY_INFO,
    ACTIVITY_INFO_FIRST_REVISION,
    thread_total_errors,
    validate_activity_records,
)
from tests.conftest import activity_records
from tests.fixtures import active_time_home, codex_time_home
from tests.fixtures import activity_levels_home as levels
from tests.fixtures import thread_fields_home as fx
from tests.fixtures import work_activity_home as work
from tests.test_work_activity import Server, rejected
from tests.test_work_activity import env as env  # noqa: F401 - pytest fixtures
from tests.test_work_activity import server as server  # noqa: F401

CLAUDE = "claude-code"
NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


def _collect(home: Path, config: Config | None = None, state: State | None = None, git: Any = None) -> Collected:
    return collect(
        config or Config(),
        Registry(adapters={CLAUDE: ClaudeCodeAdapter(), "codex": CodexAdapter()}),
        state=state,
        context_for=lambda a, roots: DiscoveryContext(home=home, env={}, roots=roots),
        git=git,
        now=NOW,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return levels.make_repo(tmp_path)


@pytest.fixture
def nested_home(tmp_path: Path, repo: Path) -> Path:
    home = tmp_path / "home"
    fx.build_codex(fx.build_claude(home, repo), repo)
    return home


def _by_thread(collected: Collected) -> dict[tuple[str, str | None, str], dict[str, Any]]:
    return {(w["tool"], w.get("thread"), w["usage_date"]): w for w in (r.to_wire(now=NOW) for r in collected.activity)}


# -- parent thread ------------------------------------------------------------------------------------


def test_claude_code_subagent_of_a_subagent_names_it(nested_home: Path) -> None:
    wires = _by_thread(_collect(nested_home))
    validate_activity_records(list(wires.values()))
    lead, helper, side = (thread_hash(CLAUDE, fx.SESSION, t) for t in (fx.LEAD, fx.HELPER, fx.SIDE))
    # The main thread's subagent and the main thread itself name no parent.
    assert "parent_thread" not in wires[(CLAUDE, lead, "2026-11-05")]
    assert "parent_thread" not in wires[(CLAUDE, None, "2026-11-05")]
    # Found from the Agent call in lead01's transcript, on every record of the thread (both days).
    assert wires[(CLAUDE, helper, "2026-11-05")]["parent_thread"] == lead
    assert wires[(CLAUDE, helper, "2026-11-06")]["parent_thread"] == lead
    # No call names side01: its .meta.json does.
    assert wires[(CLAUDE, side, "2026-11-05")]["parent_thread"] == lead


def test_codex_subagent_of_a_subagent_names_it(nested_home: Path) -> None:
    wires = _by_thread(_collect(nested_home))
    child, grandchild = (thread_hash("codex", fx.CODEX_ROOT, t) for t in (fx.CODEX_CHILD, fx.CODEX_GRANDCHILD))
    assert "parent_thread" not in wires[("codex", child, "2026-11-05")]
    assert wires[("codex", grandchild, "2026-11-05")]["parent_thread"] == child
    assert "parent_thread" not in wires[("codex", None, "2026-11-05")]


def test_a_call_decides_over_the_meta_file_and_a_thread_never_parents_itself() -> None:
    when = datetime(2026, 11, 5, 10, tzinfo=UTC)

    def event(thread: str | None, **extra: Any) -> ThreadEvent:
        return ThreadEvent(tool=CLAUDE, session_id="s", thread_id=thread, timestamp=when, kind=TOOL_END, **extra)

    events = [
        event("agent-b", parent_thread="agent-x"),  # the meta file says x
        event("agent-a", child_thread="agent-b"),  # a call in a says a started b
        event(None, child_thread="agent-a"),  # the main thread started a
        event("agent-c", parent_thread="agent-c"),  # nonsense: itself
        event("agent-d", parent_thread="agent-a"),  # only the meta file
    ]
    assert thread_parents(events) == {(CLAUDE, "s", "agent-b"): "agent-a", (CLAUDE, "s", "agent-d"): "agent-a"}


# -- active seconds and models ------------------------------------------------------------------------


def test_apportion_adds_up_exactly() -> None:
    assert apportion(10, {"a": 3.4, "b": 3.3, "c": 3.3}) == {"a": 4, "b": 3, "c": 3}
    assert apportion(0, {"a": 0.2, "b": 0.2}) == {"a": 0, "b": 0}
    assert apportion(1, {"a": 0.25, "b": 0.25}) == {"a": 1, "b": 0}  # ties: by key
    assert apportion(5, {}) == {}
    assert apportion(3, {"a": 0.0}) == {"a": 3}
    shares = {f"t{i}": 0.37 * (i + 1) for i in range(7)}
    total = round(sum(shares.values()))
    assert sum(apportion(total, shares).values()) == total


def _homes(tmp_path: Path, repo: Path) -> list[Path]:
    """Every synthetic home with thread events: subagents, issue marks, two models, midnight."""
    homes = []
    nested = tmp_path / "nested"
    fx.build_codex(fx.build_claude(nested, repo), repo)
    homes.append(nested)
    homes.append(work.build_codex(work.build_claude(tmp_path / "work")))
    active = tmp_path / "active"
    for transcript in (active_time_home.main_thread(), active_time_home.first_subagent()):
        transcript.write(active)
    active_time_home.second_subagent().write(active)
    homes.append(active)
    codex = tmp_path / "codex"
    codex_time_home.session_with_subagents(codex)
    homes.append(codex)
    return homes


def test_threads_add_up_to_the_usage_records(tmp_path: Path, repo: Path) -> None:
    for home in _homes(tmp_path, repo):
        collected = _collect(home)
        usage = [r.to_wire() for r in collected.current_records]
        activity = [r.to_wire(now=NOW) for r in collected.activity]
        assert activity and all("active_seconds" in w and "models" in w for w in activity), home.name
        assert not thread_total_errors(activity, usage, collected.usage_groups), home.name
        # Exactly, not only within: every thread of these homes has a record.
        for group in set(collected.usage_groups.values()):
            members = [u for u in usage if collected.usage_groups[u["idempotency_key"]] == group]
            keys = {u["idempotency_key"] for u in members}
            threads = [w for w in activity if w["usage_key"] in keys]
            if not threads:
                continue
            assert sum(w["active_seconds"] for w in threads) == sum(u.get("active_seconds", 0) for u in members)
            for model in {u["model"] for u in members}:
                for kind in ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h", "reasoning"):
                    used = sum(
                        u.get("tokens", {}).get(kind, 0) + (u.get("long_context_tokens") or {}).get(kind, 0)
                        for u in members
                        if u["model"] == model
                    )
                    split = sum(i["tokens"].get(kind, 0) for w in threads for i in w["models"] if i["model"] == model)
                    assert split == used, (home.name, group, model, kind)
                requests = sum(u.get("request_count", 0) for u in members if u["model"] == model)
                assert sum(i["requests"] for w in threads for i in w["models"] if i["model"] == model) == requests


def test_two_models_are_sorted_and_split_by_thread(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for transcript in (active_time_home.main_thread(), active_time_home.first_subagent()):
        transcript.write(home)
    active_time_home.second_subagent().write(home)
    collected = _collect(home)
    for wire in (r.to_wire(now=NOW) for r in collected.activity):
        models = [item["model"] for item in wire["models"]]
        assert models == sorted(models) and len(set(models)) == len(models)
    assert {item["model"] for r in collected.activity for item in r.to_wire(now=NOW)["models"]} >= {
        active_time_home.SONNET,
        active_time_home.HAIKU,
    }


def test_active_time_off_sends_no_thread_seconds(nested_home: Path) -> None:
    collected = _collect(nested_home, parse_config({"active_time": False}))
    wires = [r.to_wire(now=NOW) for r in collected.activity]
    assert wires and not any("active_seconds" in w for w in wires) and all("models" in w for w in wires)


def test_models_keep_the_twenty_biggest_and_drop_what_does_not_fit() -> None:
    def usage(name: str, tokens: int, requests: int = 1) -> ModelUsage:
        return ModelUsage(name, requests, TokenCounts(input=tokens))

    many = tuple(usage(f"m{i:02d}", 100 + i) for i in range(25))
    bad = (usage("", 5), usage("x" * 201, 5), usage("ctl\x07", 5), usage("big", 10**12 + 1), usage("r", 1, 10**8 + 1))
    record = ActivityRecord("k", "u", "codex", "s", date(2026, 11, 5), thread="t1", models=(*bad, *many))
    items = record.to_wire()["models"]
    assert len(items) == MAX_MODELS == 20
    assert [i["model"] for i in items] == [f"m{i:02d}" for i in range(5, 25)]  # the five smallest left out
    assert items[0] == {"model": "m05", "requests": 1, "tokens": {"input": 105}}
    # Fields that do not fit are left out, never sent.
    odd = ActivityRecord("k", "u", "codex", "s", date(2026, 11, 5), thread="t1", parent_thread="t1",
                         active_seconds=10_000_001)  # fmt: skip
    assert not set(odd.to_wire()) & set(ACTIVITY_OPTIONAL_FIELDS)
    assert (
        ActivityRecord("k", "u", "codex", "s", date(2026, 11, 5), parent_thread="../x").to_wire().get("parent_thread")
        is None
    )
    assert ActivityRecord("k", "u", "codex", "s", date(2026, 11, 5), models=()).to_wire()["models"] == []


# -- the gate -----------------------------------------------------------------------------------------


def test_gate_keeps_only_listed_fields() -> None:
    wire = {"idempotency_key": "k", "active_seconds": 1, "parent_thread": "p", "models": []}
    assert gate_activity_fields(wire, ()) == {"idempotency_key": "k"}
    assert gate_activity_fields(wire, ("models",)) == {"idempotency_key": "k", "models": []}
    assert gate_activity_fields(wire, ACTIVITY_OPTIONAL_FIELDS) is wire


def _push(home: Path, server: Server, state: State) -> Collected:
    collected = _collect(home, state=state)
    sink = server.sink()
    deliver(collected.records, sink, state)
    deliver_activity(collected.activity, sink, state)
    return collected


def test_a_server_listing_none_gets_byte_identical_records(nested_home: Path) -> None:
    old = Server(activity_info=dict(ACTIVITY_INFO_FIRST_REVISION))
    with State.in_memory() as state:
        collected = _push(nested_home, old, state)
        sent = [r for batch in old.activity_posts for r in batch]
        # What this reporter sent before the fields existed: the same records without them.
        before = [
            dataclasses.replace(r, active_seconds=None, parent_thread=None, models=None).to_wire()
            for r in collected.activity
        ]
        assert json.dumps(sent) == json.dumps(before)
        assert activity_known_fields(state) == frozenset()
        # Upgrading the server: every record goes again, now with the fields.
        new = Server(activity_info=dict(ACTIVITY_INFO))
        new.stored = set(old.stored)
        collected = _push(nested_home, new, state)
        resent = [r for batch in new.activity_posts for r in batch]
        assert len(resent) == len(collected.activity)
        assert all("models" in r and "active_seconds" in r for r in resent)
        assert activity_known_fields(state) == frozenset(ACTIVITY_OPTIONAL_FIELDS)
        again = Server(activity_info=dict(ACTIVITY_INFO))
        again.stored = set(old.stored)
        _push(nested_home, again, state)
        assert not again.activity_posts  # a resend of the same values is not sent at all


def test_every_request_is_a_background_call(nested_home: Path) -> None:
    server = Server()
    with State.in_memory() as state:
        _push(nested_home, server, state)
    assert len(server.headers) >= 4  # usage GET and POST, activity GET and POST
    assert all(h.get("X-Agent-Background") == "1" for h in server.headers)


def test_models_refused_by_the_totals_rule_go_again_without_them(nested_home: Path) -> None:
    def decide(index: int, record: dict[str, Any]) -> dict[str, Any] | None:
        return rejected(index, record, "invalid_record", "models.0") if "models" in record else None

    server = Server(decide=decide)  # type: ignore[arg-type]
    with State.in_memory() as state:
        collected = _collect(nested_home, state=state)
        sink = server.sink()
        deliver(collected.records, sink, state)
        summary = deliver_activity(collected.activity, sink, state)
        assert summary.models_dropped == len(collected.activity) and summary.statuses == {
            "created": len(collected.activity)
        }
        assert summary.warnings["models_dropped"] == len(collected.activity)
        first, retry = server.activity_posts
        assert all("models" in r for r in first) and not any("models" in r for r in retry)
        assert all("active_seconds" in r for r in retry)
        # The same records are not tried with their models again until they change.
        summary = deliver_activity(_collect(nested_home, state=state).activity, sink, state)
        assert summary.sent == 0 and summary.skipped_unchanged == len(collected.activity)


def test_a_cleared_group_clears_its_fields_and_keeps_its_parent() -> None:
    day = date(2026, 11, 5)
    with State.in_memory() as state:
        old = {
            "idempotency_key": "gone", "usage_key": "u", "tool": "codex", "session_id": "s",
            "usage_date": "2026-11-05", "level": "counts", "activity_version": 1, "categories": {}, "thread": "t2",
            "thread_kind": "subagent", "active_seconds": 40, "parent_thread": "t1",
            "models": [{"model": "m", "requests": 1, "tokens": {}}],
        }  # fmt: skip
        state.save_activity(old, payload_hash(old), SENT)
        current = ActivityRecord("kept", "u", "codex", "s", day)
        (cleared,) = superseded_activity([current], state)
        wire = cleared.to_wire()
        assert wire["active_seconds"] == 0 and wire["models"] == [] and wire["parent_thread"] == "t1"
        plain = {k: v for k, v in old.items() if k not in ACTIVITY_OPTIONAL_FIELDS} | {"idempotency_key": "gone2"}
        state.save_activity(plain, payload_hash(plain), SENT)
        others = [r for r in superseded_activity([current], state) if r.idempotency_key == "gone2"]
        assert not set(others[0].to_wire()) & set(ACTIVITY_OPTIONAL_FIELDS)


# -- show-payload and push --dry-run ------------------------------------------------------------------


def test_show_payload_gates_like_the_last_push(
    env: dict[str, Path],  # noqa: F811
    server: Server,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    def shown(argv: list[str]) -> list[dict[str, Any]]:
        assert cli.main(argv) == 0
        out, _ = capsys.readouterr()
        return activity_records(out)

    # Before any push the server's list is not known: the fields are shown as a new server gets them.
    before = shown(["show-payload", "--no-git"])
    assert before and all("models" in r for r in before)
    assert shown(["push", "--dry-run", "--no-git"]) == before
    server.activity_info = dict(ACTIVITY_INFO_FIRST_REVISION)
    assert cli.main(["push", "--no-git"]) == 0
    capsys.readouterr()
    sent = [r for batch in server.activity_posts for r in batch]
    assert sent and not any(name in r for r in sent for name in ACTIVITY_OPTIONAL_FIELDS)
    assert shown(["show-payload", "--no-git", "--all"]) == sent
    assert shown(["push", "--dry-run", "--no-git", "--all"]) == sent
    # The server is upgraded: the next push sends every record again, with the fields, as the preview says.
    server.activity_info = dict(ACTIVITY_INFO)
    cli.main(["doctor"])
    out, _ = capsys.readouterr()
    assert "thread fields: active_seconds, models, parent_thread" in out
    still_old = shown(["show-payload", "--no-git"])
    assert still_old == []  # gated like the last push: nothing changed for that server
    assert cli.main(["push", "--no-git"]) == 0
    capsys.readouterr()
    resent = server.activity_posts[-1]
    assert len(resent) == len(sent) and all("models" in r for r in resent)
    assert shown(["show-payload", "--no-git", "--all"]) == resent


def test_a_memo_of_an_older_reporter_counts_as_no_fields(tmp_path: Path) -> None:
    with State(tmp_path / "state.db") as state:
        assert activity_known_fields(state) is None
        state.set_meta(ACTIVITY_SUPPORTED_META, json.dumps({"url": "x", "supported": True, "levels": ["counts"]}))
        assert activity_known_fields(state) == frozenset()
        memo = {"url": "x", "supported": True, "levels": ["counts"], "optional_fields": ["models"]}
        state.set_meta(ACTIVITY_SUPPORTED_META, json.dumps(memo))
        assert activity_known_fields(state) == frozenset({"models"})


# -- privacy ------------------------------------------------------------------------------------------


def _state_text(state: State) -> str:
    import zlib

    parts: list[str] = []
    for (table,) in state.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for row in state.db.execute(f"SELECT * FROM {table}").fetchall():  # noqa: S608 - names from sqlite_master
            for value in tuple(row):
                if isinstance(value, bytes):
                    with contextlib.suppress(zlib.error):
                        value = zlib.decompress(value)
                    parts.append(value.decode("utf-8", errors="replace"))
                else:
                    parts.append(str(value))
    return "\n".join(parts)


@pytest.mark.parametrize("level", ["counts", "names", "commits"])
def test_canaries_never_leave_with_the_thread_fields(nested_home: Path, repo: Path, level: str) -> None:
    raw = "".join(p.read_text("utf-8", errors="replace") for p in nested_home.rglob("*") if p.is_file())
    for canary in fx.CANARIES:
        assert canary in raw, f"canary {canary!r} is not planted"
    config = parse_config({"activity": {"level": level}})
    console = io.StringIO()
    json_out = io.StringIO()
    server = Server()
    with State.in_memory() as state, contextlib.redirect_stdout(console), contextlib.redirect_stderr(console):
        collected = _collect(nested_home, config, state, GitInfo(runner=levels.FakeGit(repo)))
        assert {r.level for r in collected.activity} == {level}
        JsonSink(stream=json_out).send_activity([r.to_wire() for r in collected.activity])
        sink = server.sink()
        deliver(collected.records, sink, state)
        deliver_activity(collected.activity, sink, state)
        stored = _state_text(state)
        reprs = "".join(repr(r) for r in collected.activity)
    sent = [r for batch in server.activity_posts for r in batch]
    assert any("parent_thread" in r for r in sent) and all("models" in r for r in sent)
    outputs = {
        "json sink": json_out.getvalue(),
        "http bodies": json.dumps(server.activity_posts) + json.dumps(server.usage_posts),
        "console": console.getvalue(),
        "state": stored,
        "records": reprs,
    }
    for canary in fx.CANARIES:
        for where, text in outputs.items():
            assert canary not in text, f"canary {canary!r} leaked into the {where} at {level}"
    # The thread fields carry numbers, model names of the usage records and thread hashes only.
    models = {r["model"] for batch in server.usage_posts for r in batch}
    threads = {r.get("thread") for r in sent}
    for record in sent:
        assert record.get("parent_thread") in threads | {None}
        for item in record["models"]:
            assert item["model"] in models and set(item) == {"model", "requests", "tokens"}
            assert all(isinstance(v, int) for v in item["tokens"].values()) and isinstance(item["requests"], int)
        assert isinstance(record["active_seconds"], int)
    # No local id of a subagent is sent, only hashes.
    for local in ("lead01", "help01", "side01", fx.CODEX_CHILD, fx.CODEX_GRANDCHILD):
        assert local not in outputs["http bodies"] and local not in outputs["json sink"]


def test_a_failed_resend_without_models_is_tried_again(nested_home: Path) -> None:
    def decide(index: int, record: dict[str, Any]) -> dict[str, Any] | None:
        return rejected(index, record, "invalid_record", "models.0") if "models" in record else None

    server = Server(decide=decide, activity_status=[200, 401])  # type: ignore[arg-type]
    with State.in_memory() as state:
        collected = _collect(nested_home, state=state)
        sink = server.sink()
        deliver(collected.records, sink, state)
        summary = deliver_activity(collected.activity, sink, state)
        assert summary.error and summary.models_dropped == 0 and "models_dropped" not in summary.warnings
        assert summary.statuses == {"pending": len(collected.activity)}
        healthy = Server(decide=decide)  # type: ignore[arg-type]
        healthy.stored = set(server.stored)
        summary = deliver_activity(_collect(nested_home, state=state).activity, healthy.sink(), state)
        assert summary.models_dropped == len(collected.activity) and summary.error is None


def test_a_cleared_group_takes_the_parent_of_todays_records() -> None:
    day = date(2026, 11, 5)
    with State.in_memory() as state:
        old = {
            "idempotency_key": "gone", "usage_key": "u", "tool": "codex", "session_id": "s",
            "usage_date": "2026-11-05", "level": "counts", "activity_version": 1, "categories": {}, "thread": "t2",
            "thread_kind": "subagent", "parent_thread": "t1",
        }  # fmt: skip
        state.save_activity(old, payload_hash(old), SENT)
        current = ActivityRecord("kept", "u", "codex", "s", day, thread="t2", thread_kind="subagent")
        (cleared,) = superseded_activity([current], state)
        assert cleared.parent_thread is None  # today's record of the thread names none: the main thread
        moved = dataclasses.replace(current, parent_thread="t9")
        (cleared,) = superseded_activity([moved], state)
        assert cleared.parent_thread == "t9"


def test_a_thread_with_requests_in_a_record_without_seconds_sends_none() -> None:
    from ai_usage_reporter.model import UsageEvent
    from ai_usage_reporter.pipeline import thread_figures

    when = datetime(2026, 11, 5, 10, tzinfo=UTC)
    day = when.date()

    def request(model: str, thread: str | None) -> UsageEvent:
        return UsageEvent(tool="codex", session_id="s", model=model, timestamp=when, tokens=TokenCounts(input=10),
                          thread=thread)  # fmt: skip

    events = [request("a", None), request("b", None), request("a", "t1")]
    activity = [((0.0, 4.0),), ((4.0, 6.0),), ((0.0, 3.0),)]
    figures = thread_figures(
        events, activity, None, {("codex", "s", day, None, "a"): 7, ("codex", "s", day, None, "b"): None}
    )
    assert figures[("codex", "s", None, day, None)].active_seconds is None  # part of its time is not sent
    assert figures[("codex", "s", "t1", day, None)].active_seconds == 3
