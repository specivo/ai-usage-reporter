"""The conformance kit every adapter passes.

Subclass :class:`AdapterConformance` in a test module (the subclass name must
start with ``Test`` so pytest collects it) and point it at a fake home
directory holding the tool's logs::

    class TestMyToolAdapter(AdapterConformance):
        adapter = MyToolAdapter()
        fixture_home = Path(__file__).parent / "fixtures" / "mytool" / "home"
        golden = Path(__file__).parent / "fixtures" / "mytool" / "golden.json"
        canaries = ("CANARY-PROMPT-1", "CANARY-TOOL-OUTPUT-1", "CANARY-PATH-1")

The inherited tests check that:

- the fixtures produce the golden records (set ``AI_USAGE_UPDATE_GOLDEN=1``
  to write them);
- every record is valid against the vendored contract schema (needs the
  ``jsonschema`` package, a test dependency only);
- parsing again with the state database gives the same records and sends
  nothing new;
- copies of every log file change nothing (cross-file deduplication);
- the canary strings planted in prompts, tool output and paths never reach
  any sink, the state ledger or the console;
- the work activity records are valid against the vendored
  ``specivo.agent-activity.v1`` schema and the server's rules, carry no key above
  their level, are sent after the usage records with the same API key, and are
  not sent again when unchanged; no canary reaches them or their ledger;
- the threads' ``active_seconds`` add up to the usage records' of each group
  (session, day and issue segment), and their ``models`` never exceed the usage
  records of the same session, day, segment and model (the server's totals rule);
- a server that lists none of the optional activity fields gets none of them.

Nothing here needs pytest; the tests are plain ``assert`` methods.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any, ClassVar

from ai_usage_reporter.activity_record import ACTIVITY_SCHEMA
from ai_usage_reporter.adapters import Adapter, DiscoveryContext, Registry
from ai_usage_reporter.config import Config
from ai_usage_reporter.model import UsageEvent
from ai_usage_reporter.pipeline import Collected, collect, deliver, deliver_activity
from ai_usage_reporter.sinks import make_batch
from ai_usage_reporter.sinks.json_sink import JsonSink
from ai_usage_reporter.sinks.specivo import HttpResponse, SpecivoSink
from ai_usage_reporter.state import State

UPDATE_ENV = "AI_USAGE_UPDATE_GOLDEN"


def contract_file(name: str) -> dict[str, Any]:
    """A file of the vendored contract, e.g. ``record.schema.json``."""
    data: dict[str, Any] = json.loads(files("ai_usage_reporter.contract").joinpath("v1", name).read_text("utf-8"))
    return data


def activity_contract_file(name: str) -> dict[str, Any]:
    """A file of the vendored work activity contract, e.g. ``record.schema.json``."""
    text = files("ai_usage_reporter.contract").joinpath("agent-activity", "v1", name).read_text("utf-8")
    data: dict[str, Any] = json.loads(text)
    return data


def activity_validator(name: str = "batch.schema.json") -> Any:
    """A ``jsonschema`` validator for a work activity contract schema."""
    import jsonschema
    from referencing import Registry as RefRegistry
    from referencing import Resource

    resources = []
    for schema_name in ("batch.schema.json", "record.schema.json", "result.schema.json", "info.schema.json"):
        schema = activity_contract_file(schema_name)
        resources.append((schema["$id"], Resource.from_contents(schema)))
    registry = RefRegistry().with_resources(resources)
    schema = activity_contract_file(name)
    validator_class = jsonschema.validators.validator_for(schema)
    return validator_class(schema, registry=registry, format_checker=validator_class.FORMAT_CHECKER)


#: The record properties of each activity level (``any``: every level).
ACTIVITY_LEVEL_FIELDS: dict[str, frozenset[str]] = {
    "any": frozenset(
        {"idempotency_key", "usage_key", "tool", "session_id", "usage_date", "level", "activity_version",
         "on_behalf_of"}
    ),
    "counts": frozenset(
        {"thread", "thread_kind", "categories", "files_changed", "lines_added", "lines_removed", "subagents_spawned",
         "test_runs", "timeline", "active_seconds", "parent_thread", "models"}
    ),
    "names": frozenset({"mcp_servers", "commands", "files", "files_outside", "agent_type"}),
    "commits": frozenset({"commits"}),
}  # fmt: skip


def activity_rule_errors(record: Mapping[str, Any]) -> list[str]:
    """The server's rules beyond the schema that *record* breaks (the field each names), as the contract states."""
    levels = ("counts", "names", "commits")
    level = record.get("level")
    allowed = set(ACTIVITY_LEVEL_FIELDS["any"])
    for name in levels[: levels.index(level) + 1] if level in levels else ():
        allowed |= ACTIVITY_LEVEL_FIELDS[name]
    errors = [key for key in record if key not in allowed]
    if errors:
        return errors  # the level check comes first
    test_runs = record.get("test_runs")
    if isinstance(test_runs, dict) and test_runs.get("failed", 0) > test_runs.get("count", 0):
        errors.append("test_runs.failed")
    parent = record.get("parent_thread")
    if parent is not None and parent == record.get("thread"):
        errors.append("parent_thread")
    seen: set[object] = set()
    for index, item in enumerate(record.get("models") or ()):
        model_name = item.get("model") if isinstance(item, dict) else None
        if model_name in seen:
            errors.append(f"models.{index}.model")
        seen.add(model_name)
    timeline = record.get("timeline") or []
    day = datetime.fromisoformat(str(record["usage_date"])).replace(tzinfo=UTC)
    low, high = day - timedelta(days=1), min(day + timedelta(days=2), datetime.now(UTC))
    previous_end: datetime | None = None
    for index, (start_text, end_text, _category) in enumerate(timeline):
        start = datetime.fromisoformat(start_text.replace("Z", "+00:00"))
        end = datetime.fromisoformat(end_text.replace("Z", "+00:00"))
        if not start < end or start < low or end > high or (previous_end is not None and start < previous_end):
            errors.append(f"timeline.{index}")
        previous_end = end
    return errors


def thread_total_errors(
    activity: Sequence[Mapping[str, Any]], usage: Sequence[Mapping[str, Any]], group_of: Mapping[str, Any]
) -> list[str]:
    """Where *activity* breaks the totals against the *usage* records it goes with (both as sent).

    *group_of* maps each usage record's key to its group (session, day and issue segment; see
    :attr:`~ai_usage_reporter.pipeline.Collected.usage_groups`); an activity record's group is its anchor's.
    Per group the threads' ``active_seconds`` must add up to the usage records' (when every record carries
    it), and per group and model the threads' tokens of each class must not exceed the usage records' (the
    server's totals rule is per day across segments, so this is stricter). Each error names the group and
    what is wrong, never a value.
    """
    by_key = {u["idempotency_key"]: u for u in usage}
    errors: list[str] = []
    groups: dict[Any, list[Mapping[str, Any]]] = {}
    for record in activity:
        anchor = by_key.get(record["usage_key"])
        if anchor is None:
            errors.append(f"{record['usage_key']}: no usage record")
            continue
        groups.setdefault(group_of[anchor["idempotency_key"]], []).append(record)
    for group, records in groups.items():
        members = [u for u in usage if group_of.get(u["idempotency_key"]) == group]
        if all("active_seconds" in r for r in records) and all("active_seconds" in u for u in members):
            if sum(r["active_seconds"] for r in records) != sum(u["active_seconds"] for u in members):
                errors.append(f"{group}: active_seconds do not add up")
        totals: dict[tuple[str, str], int] = {}
        for record in members:
            for tokens in (record.get("tokens") or {}, record.get("long_context_tokens") or {}):
                for kind, number in tokens.items():
                    totals[(record["model"], kind)] = totals.get((record["model"], kind), 0) + number
        spent: dict[tuple[str, str], int] = {}
        for record in records:
            for item in record.get("models") or ():
                for kind, number in item["tokens"].items():
                    spent[(item["model"], kind)] = spent.get((item["model"], kind), 0) + number
        for key, number in spent.items():
            if number > totals.get(key, 0):
                errors.append(f"{group}: models {key[0]} {key[1]} above the usage records")
    return errors


def validate_activity_records(records: Sequence[dict[str, Any]]) -> None:
    """Raise if any activity record breaks the activity contract: its schema, its level, or the server's rules."""
    validator = activity_validator("record.schema.json")
    for record in records:
        validator.validate(record)
        errors = activity_rule_errors(record)
        assert not errors, f"activity record breaks the server's rules at {errors}"
    if records:
        activity_validator("batch.schema.json").validate(make_batch(list(records)[:500], ACTIVITY_SCHEMA))


def schema_validator(name: str = "batch.schema.json") -> Any:
    """A ``jsonschema`` validator for a contract schema, with the cross-file refs resolved."""
    try:
        import jsonschema
        from referencing import Registry as RefRegistry
        from referencing import Resource
    except ImportError as exc:  # pragma: no cover - only without the test dependency
        raise RuntimeError("schema validation needs the jsonschema package (a test dependency)") from exc
    resources = []
    for schema_name in ("batch.schema.json", "record.schema.json", "result.schema.json", "info.schema.json"):
        schema = contract_file(schema_name)
        resources.append((schema["$id"], Resource.from_contents(schema)))
    registry = RefRegistry().with_resources(resources)
    schema = contract_file(name)
    validator_class = jsonschema.validators.validator_for(schema)
    return validator_class(schema, registry=registry, format_checker=validator_class.FORMAT_CHECKER)


def validate_records(records: Sequence[dict[str, Any]]) -> None:
    """Raise if any record (or the batch around up to 500 of them) breaks the contract schema."""
    record_validator = schema_validator("record.schema.json")
    for record in records:
        record_validator.validate(record)
    if records:
        schema_validator("batch.schema.json").validate(make_batch(list(records)[:500]))


def fixed_now(events: Sequence[UsageEvent]) -> datetime:
    latest = max((e.timestamp for e in events), default=datetime(2026, 1, 1, tzinfo=UTC))
    return latest + timedelta(days=1)


ACTIVITY_INFO = {
    "versions": [ACTIVITY_SCHEMA], "max_records": 500, "max_bytes": 1048576, "max_age_days": 400,
    "rate_limit": {"requests": 60, "window_seconds": 60}, "server_time": "2026-01-01T00:00:00Z",
    "levels": ["counts", "names", "commits"],
    "categories": ["read", "search", "edit", "shell", "test", "git", "web", "subagent", "mcp", "other"],
    "limits": {"timeline": 300, "mcp_servers": 50, "commands": 100, "files": 200, "commits": 100, "models": 20},
    "optional_fields": ["active_seconds", "parent_thread", "models"],
}  # fmt: skip
#: The answer of a server of the contract's first revision: no optional fields.
ACTIVITY_INFO_FIRST_REVISION = {
    **ACTIVITY_INFO,
    "limits": {"timeline": 300, "mcp_servers": 50, "commands": 100, "files": 200, "commits": 100},
    "optional_fields": [],
}


class _Fake:
    """A Specivo server that accepts everything (usage and work activity) and keeps the request bodies."""

    def __init__(self, activity_info: Mapping[str, Any] | None = None) -> None:
        self.bodies: list[bytes] = []
        self.activity_bodies: list[bytes] = []
        self.keys: set[str] = set()
        self.activity_info = activity_info or ACTIVITY_INFO
        self.headers: list[Mapping[str, str]] = []

    def __call__(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        self.headers.append(dict(headers))
        if url.endswith("/agent-activity/ingest"):
            return self._activity(method, body)
        if method == "GET":
            info = {"versions": ["specivo.ai-usage.v1"], "max_records": 500, "max_bytes": 1048576,
                    "server_time": "2026-01-01T00:00:00Z", "tools": []}  # fmt: skip
            return HttpResponse(200, {}, json.dumps(info).encode())
        assert body is not None
        self.bodies.append(body)
        records = json.loads(body)["records"]
        self.keys.update(r["idempotency_key"] for r in records)
        results = [
            {"index": i, "idempotency_key": r["idempotency_key"], "status": "created", "entry_id": i + 1,
             "revision": 1, "attribution": {"method": "none"}, "warnings": [], "error": None}
            for i, r in enumerate(records)
        ]  # fmt: skip
        summary = {"received": len(records), "created": len(records), "updated": 0, "unchanged": 0, "rejected": 0}
        answer = {"schema": "specivo.ai-usage.v1", "server_time": "2026-01-01T00:00:00Z", "summary": summary,
                  "results": results, "warnings": []}  # fmt: skip
        return HttpResponse(200, {}, json.dumps(answer).encode())

    def _activity(self, method: str, body: bytes | None) -> HttpResponse:
        if method == "GET":
            return HttpResponse(200, {}, json.dumps(self.activity_info).encode())
        assert body is not None
        self.activity_bodies.append(body)
        records = json.loads(body)["records"]
        results = []
        for i, r in enumerate(records):
            found = r["usage_key"] in self.keys
            error = None if found else {"code": "usage_not_found", "message": "no such usage entry"}
            results.append(
                {"index": i, "idempotency_key": r["idempotency_key"], "status": "created" if found else "rejected",
                 "activity_id": i + 1 if found else None, "revision": 1 if found else None,
                 "usage_entry_id": 1 if found else None, "warnings": [], "error": error}
            )  # fmt: skip
        answer = {"schema": ACTIVITY_SCHEMA, "server_time": "2026-01-01T00:00:00Z", "results": results,
                  "summary": {"received": len(records)}, "warnings": []}  # fmt: skip
        return HttpResponse(200, {}, json.dumps(answer).encode())


class AdapterConformance:
    adapter: ClassVar[Adapter]
    fixture_home: ClassVar[Path]
    golden: ClassVar[Path]
    #: Strings planted in prompts, tool output and paths of the fixtures.
    canaries: ClassVar[tuple[str, ...]] = ()
    #: Environment for discovery; ``{home}`` in a value is the fake home directory.
    env: ClassVar[Mapping[str, str]] = {}
    config: ClassVar[Config] = Config()

    # -- helpers -------------------------------------------------------------------

    def _context(self, home: Path) -> DiscoveryContext:
        env = {k: v.replace("{home}", str(home)) for k, v in self.env.items()}
        return DiscoveryContext(home=home, env=env)

    def collect(self, home: Path, state: State | None = None) -> Collected:
        registry = Registry(adapters={self.adapter.name: self.adapter})
        events: list[UsageEvent] = []
        for src in self.adapter.discover(self._context(home)):
            events.extend(self.adapter.parse(src))
        return collect(
            self.config,
            registry,
            state=state,
            context_for=lambda adapter, roots: DiscoveryContext(home=home, env=self._context(home).env, roots=roots),
            git=None,
            now=fixed_now(events),
        )

    def records(self, home: Path, state: State | None = None) -> list[dict[str, Any]]:
        return [r.to_wire() for r in self.collect(home, state).records]

    def copy_home(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        tmp = tempfile.TemporaryDirectory()
        home = Path(tmp.name) / "home"
        shutil.copytree(self.fixture_home, home)
        return tmp, home

    def duplicate(self, home: Path) -> None:
        """Copy every discovered log file into a ``copy`` directory beside it."""
        for src in list(self.adapter.discover(self._context(home))):
            target = src.path.parent / "copy" / src.path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src.path, target)

    # -- the tests -----------------------------------------------------------------

    def test_golden(self) -> None:
        tmp, home = self.copy_home()
        with tmp:
            records = self.records(home)
        assert records, "the fixtures produce no records"
        text = json.dumps(records, indent=2, sort_keys=True) + "\n"
        if os.environ.get(UPDATE_ENV):
            self.golden.write_text(text, encoding="utf-8")
        assert self.golden.exists(), f"no golden file; run with {UPDATE_ENV}=1 to write it"
        assert json.loads(self.golden.read_text("utf-8")) == json.loads(text)

    def test_records_match_contract_schema(self) -> None:
        tmp, home = self.copy_home()
        with tmp:
            validate_records(self.records(home))

    def test_activity_records_match_their_contract(self) -> None:
        tmp, home = self.copy_home()
        with tmp:
            collected = self.collect(home)
        usage_keys = {r.idempotency_key for r in collected.records}
        wires = [r.to_wire() for r in collected.activity]
        validate_activity_records(wires)
        assert len({w["idempotency_key"] for w in wires}) == len(wires), "two activity records share a key"
        assert all(w["usage_key"] in usage_keys for w in wires), "an activity record names no collected usage record"

    def test_activity_goes_after_its_usage_and_once(self) -> None:
        tmp, home = self.copy_home()
        with tmp, State.in_memory() as state:
            collected = self.collect(home, state)
            fake = _Fake()
            sink = SpecivoSink("https://specivo.invalid", "spv_test", transport=fake, sleep=lambda s: None)
            deliver(collected.records, sink, state)
            first = deliver_activity(collected.activity, sink, state)
            assert first.sent == len(collected.activity) and not first.errors
            again = deliver_activity(self.collect(home, state).activity, sink, state)
            assert again.sent == 0 and again.skipped_unchanged == len(collected.activity)

    def test_thread_fields_add_up_to_the_usage_records(self) -> None:
        tmp, home = self.copy_home()
        with tmp:
            collected = self.collect(home)
        usage = [r.to_wire() for r in collected.records]
        activity = [r.to_wire() for r in collected.activity]
        errors = thread_total_errors(activity, usage, collected.usage_groups)
        assert not errors, f"thread fields break the totals: {errors}"
        for wire in activity:
            models = [item["model"] for item in wire.get("models") or ()]
            assert models == sorted(models), "models are not sorted by model"

    def test_a_server_listing_no_thread_fields_gets_none(self) -> None:
        tmp, home = self.copy_home()
        with tmp, State.in_memory() as state:
            collected = self.collect(home, state)
            fake = _Fake(ACTIVITY_INFO_FIRST_REVISION)
            sink = SpecivoSink("https://specivo.invalid", "spv_test", transport=fake, sleep=lambda s: None)
            deliver(collected.records, sink, state)
            deliver_activity(collected.activity, sink, state)
            sent = [r for body in fake.activity_bodies for r in json.loads(body)["records"]]
            assert len(sent) == len(collected.activity)
            assert not any(name in r for r in sent for name in ("active_seconds", "parent_thread", "models"))
            assert all(h.get("X-Agent-Background") == "1" for h in fake.headers), "a request is not a background call"

    def test_idempotent_reparse(self) -> None:
        tmp, home = self.copy_home()
        with tmp, State.in_memory() as state:
            first = self.collect(home, state)
            fake = _Fake()
            sink = SpecivoSink("https://specivo.invalid", "spv_test", transport=fake, sleep=lambda s: None)
            sent = deliver(first.records, sink, state)
            assert sent.sent == len(first.records)
            second = self.collect(home, state)
            assert [r.to_wire() for r in second.records] == [r.to_wire() for r in first.records]
            assert all(report.parsed == 0 for report in second.reports.values()), "unchanged files were parsed again"
            again = deliver(second.records, sink, state)
            assert again.sent == 0 and again.skipped_unchanged == len(first.records)

    def test_duplicate_files_change_nothing(self) -> None:
        tmp, home = self.copy_home()
        with tmp:
            before = self.records(home)
            self.duplicate(home)
            after = self.records(home)
        assert after == before

    def test_canaries_never_leave(self) -> None:
        assert self.canaries, "set canaries: strings planted in prompts, tool output and paths"
        tmp, home = self.copy_home()
        with tmp:
            # The canaries must really be in the fixtures, or this test proves nothing.
            raw = "".join(p.read_text("utf-8", errors="replace") for p in home.rglob("*") if p.is_file())
            raw += "".join(str(p) for p in home.rglob("*"))
            for canary in self.canaries:
                assert canary in raw, f"canary {canary!r} is not planted in the fixtures"
            console = io.StringIO()
            json_out = io.StringIO()
            fake = _Fake()
            with State.in_memory() as state, contextlib.redirect_stdout(console), contextlib.redirect_stderr(console):
                collected = self.collect(home, state)
                wires = [r.to_wire() for r in collected.records]
                JsonSink(stream=json_out).send(wires)
                JsonSink(stream=json_out).send_activity([r.to_wire() for r in collected.activity])
                sink = SpecivoSink("https://specivo.invalid", "spv_test", transport=fake, sleep=lambda s: None)
                deliver(collected.records, sink, state)
                deliver_activity(collected.activity, sink, state)
                ledger = "".join(str(tuple(row)) for row in state.db.execute("SELECT * FROM buckets"))
                ledger += "".join(str(tuple(row)) for row in state.db.execute("SELECT * FROM activity"))
                reprs = "".join(repr(r) for r in [*collected.records, *collected.activity])
            outputs = {
                "json sink": json_out.getvalue(),
                "http bodies": b"".join([*fake.bodies, *fake.activity_bodies]).decode("utf-8", errors="replace"),
                "console": console.getvalue(),
                "state ledger": ledger,
                "records": reprs,
            }
            for canary in self.canaries:
                for where, text in outputs.items():
                    assert canary not in text, f"canary {canary!r} leaked into the {where}"
