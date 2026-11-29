"""The work activity record (``specivo.agent-activity.v1``) and its only serializer.

**Privacy is enforced here**, as for usage records (:mod:`ai_usage_reporter.record`).
:class:`ActivityRecord` has exactly the contract's fields: keys, the tool, the
session id (opaque), the UTC day, a hashed thread id, counts, seconds and a
labelled timeline (level ``counts``); MCP server names, command names, edited
files by repository-relative path, the number of files not named and the
subagent type (level ``names``); commits (level ``commits``).

:meth:`ActivityRecord.to_wire` builds the JSON object field by field and checks
every value against the contract: categories from the fixed list, counts within
0 to 10^9, ``failed <= count``, timeline segments sorted, not overlapping,
within 24 hours of the day and not in the future (segments that break a rule are
left out). A required value that does not fit raises :class:`ActivityRecordError`.

**Levels** (:data:`LEVELS`): ``off`` (nothing is sent), ``counts``, ``names``,
``commits``. A property of a level above the record's is **never built**, even
when the record object holds its values (the server rejects such a key, even
for ``null``). The ``names`` values are checked once more against the
allow-lists of :mod:`ai_usage_reporter.activity_names` (a server, command or
subagent type that is not allowed becomes ``other``, a path that is not safe is
counted in ``files_outside``), and commit subjects and branches are cleaned
again, so nothing that slipped past an adapter can be sent.

**Optional fields** (:data:`ACTIVITY_OPTIONAL_FIELDS`, level ``counts``): the
thread's ``active_seconds``, its ``parent_thread`` (the hash of the subagent
thread that started it) and ``models`` (its tokens and requests by model). They
are numbers, model names already sent with usage, and a thread hash.
:func:`gate_activity_fields` removes the ones a server does not list in its
``optional_fields``, so a server that lists none gets exactly the record it got
before they existed. A value that does not fit is left out, never sent.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from ai_usage_reporter.activity_names import (
    AGENT_TYPE,
    COMMAND_NAME,
    GIT_VERBS,
    KNOWN_COMMANDS,
    OTHER,
    SLUG,
    clean_subject,
    looks_secret,
    safe_relative_path,
)
from ai_usage_reporter.model import TOKEN_CLASSES, TokenCounts
from ai_usage_reporter.record import MAX_ACTIVE_SECONDS, SPAN_DAY_MARGIN, canonical_json, opaque_session_id
from ai_usage_reporter.work_activity import (
    ACTIVITY_VERSION,
    CATEGORIES,
    MAX_COMMANDS,
    MAX_FILES,
    MAX_MCP_SERVERS,
    MAX_TIMELINE,
)

#: The contract version of activity batches.
ACTIVITY_SCHEMA = "specivo.agent-activity.v1"
#: The privacy levels of the config, from the least to the most revealing.
LEVELS: tuple[str, ...] = ("off", "counts", "names", "commits")
OFF = "off"
COUNTS = "counts"
NAMES = "names"
COMMITS = "commits"
#: The highest level this reporter builds.
BUILT_LEVEL = COMMITS
DEFAULT_LEVEL = COUNTS
THREAD_KINDS = ("main", "subagent")
MAX_COUNT = 10**9
MAX_COMMITS = 100
#: Record properties added within v1 (all level ``counts``): sent only to a server that lists them.
ACTIVITY_OPTIONAL_FIELDS: tuple[str, ...] = ("active_seconds", "parent_thread", "models")
#: The contract's limits of a ``models`` item and of the list.
MAX_MODELS = 20
MAX_MODEL_NAME = 200
MAX_MODEL_REQUESTS = 100_000_000
MAX_MODEL_TOKENS = 10**12

_KEY = re.compile(r"^[\x21-\x7e]{1,128}$")
_TOOL = re.compile(r"^[a-z0-9][a-z0-9-]{1,49}$")
_THREAD = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_COMMITTED_AT = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_BRANCH_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")


class ActivityRecordError(ValueError):
    """A required field cannot be expressed in the contract."""


def lowest_level(*levels: str) -> str:
    """The least revealing of *levels*."""
    return min(levels, key=LEVELS.index)


def reaches(level: str, wanted: str) -> bool:
    """Whether *level* sends everything of *wanted* (``names`` reaches ``counts``)."""
    return level in LEVELS and LEVELS.index(level) >= LEVELS.index(wanted)


@dataclass(frozen=True, slots=True)
class CommitDetail:
    """One commit of a ``commits`` record: full SHA, branch, commit time (``...Z``) and subject line."""

    sha: str
    branch: str | None = None
    committed_at: str | None = None
    subject: str | None = None


@dataclass(frozen=True, slots=True)
class ModelUsage:
    """A thread's share of its group's usage of one model: the requests and the tokens of its own requests."""

    model: str
    requests: int
    tokens: TokenCounts


def thread_hash(tool: str, session_id: str, thread: str) -> str:
    """The opaque id sent for a thread (a subagent): never its name, only a hash of it."""
    return hashlib.sha256(f"v1|thread|{tool}|{session_id}|{thread}".encode()).hexdigest()[:32]


def activity_key(tool: str, session_id: str, thread: str | None, usage_date: date, issue: str | None) -> str:
    """The contract's recommended key: SHA-256 of ``v1|activity|<tool>|<session>|<thread or ->|<day>|<issue or ->``."""
    text = f"v1|activity|{tool}|{session_id}|{thread or '-'}|{usage_date.isoformat()}|{issue.upper() if issue else '-'}"
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ActivityRecord:
    """One ``counts`` level activity record: the complete summary of one session, thread, UTC day and issue segment.

    ``session_id`` is the opaque id sent for usage, and ``thread`` already the
    hashed thread id (``None`` for the main thread).
    """

    idempotency_key: str
    usage_key: str
    tool: str
    session_id: str
    usage_date: date
    level: str = COUNTS
    activity_version: int = ACTIVITY_VERSION
    #: (category, runs, seconds).
    categories: tuple[tuple[str, int, int], ...] = ()
    thread: str | None = None
    thread_kind: str | None = None
    files_changed: int | None = None
    lines_added: int | None = None
    lines_removed: int | None = None
    subagents_spawned: int | None = None
    #: (runs, failed).
    test_runs: tuple[int, int] | None = None
    #: (start, end, category) in whole POSIX seconds.
    timeline: tuple[tuple[int, int, str], ...] | None = None
    on_behalf_of: str | None = None
    #: Level ``names``: (server, runs, seconds), (name, runs, failed), (path, edits, added, removed),
    #: files not named, and the subagent type.
    mcp_servers: tuple[tuple[str, int, int], ...] | None = None
    commands: tuple[tuple[str, int, int], ...] | None = None
    files: tuple[tuple[str, int, int, int], ...] | None = None
    files_outside: int | None = None
    agent_type: str | None = None
    #: Level ``commits``.
    commits: tuple[CommitDetail, ...] | None = None
    #: Optional fields (level ``counts``, see the module docs): the thread's active seconds, the hashed
    #: thread of the subagent that started it, and its usage by model. ``None``: left out.
    active_seconds: int | None = None
    parent_thread: str | None = None
    models: tuple[ModelUsage, ...] | None = None
    #: Not a contract field: the command names this record may send (the built-in list and the person's
    #: ``extra_commands``); the serializer sends any other name as ``other``.
    allowed_commands: frozenset[str] = field(default=KNOWN_COMMANDS, repr=False, compare=False)

    def to_wire(self, now: datetime | None = None) -> dict[str, Any]:
        return to_wire(self, now)

    def payload_hash(self) -> str:
        return hashlib.sha256(canonical_json(self.to_wire()).encode()).hexdigest()


def _count(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_COUNT:
        raise ActivityRecordError(f"{name} out of range")
    return value


def _second(value: int) -> str:
    return datetime.fromtimestamp(value, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _timeline(record: ActivityRecord, now: datetime) -> list[list[str]]:
    day = datetime(record.usage_date.year, record.usage_date.month, record.usage_date.day, tzinfo=UTC)
    low = (day - SPAN_DAY_MARGIN).timestamp()
    high = min(day + timedelta(days=1) + SPAN_DAY_MARGIN, now).timestamp()
    out: list[list[str]] = []
    last_end: int | None = None
    for start, end, category in record.timeline or ():
        if category not in CATEGORIES or not isinstance(start, int) or not isinstance(end, int):
            continue
        if not (low <= start < end <= high) or (last_end is not None and start < last_end):
            continue
        out.append([_second(start), _second(end), category])
        last_end = end
        if len(out) == MAX_TIMELINE:
            break
    return out


def to_wire(record: ActivityRecord, now: datetime | None = None) -> dict[str, Any]:
    """The JSON object of one activity record, built from the allow-list below and nothing else."""
    now = now or datetime.now(UTC)
    if not _KEY.match(record.idempotency_key):
        raise ActivityRecordError("idempotency_key is not printable ASCII of 1..128 characters")
    if not _KEY.match(record.usage_key):
        raise ActivityRecordError("usage_key is not printable ASCII of 1..128 characters")
    if not _TOOL.match(record.tool):
        raise ActivityRecordError("tool is not a valid slug")
    session = opaque_session_id(record.session_id) if record.session_id else ""
    if not 1 <= len(session) <= 200:
        raise ActivityRecordError("session_id is empty or too long")
    if record.level not in (COUNTS, NAMES, COMMITS):
        raise ActivityRecordError("unknown level")
    if isinstance(record.activity_version, bool) or record.activity_version != ACTIVITY_VERSION:
        raise ActivityRecordError("activity_version must be 1")
    categories: dict[str, dict[str, int]] = {}
    for name, runs, seconds in record.categories:
        if name not in CATEGORIES or name in categories:
            raise ActivityRecordError("unknown or repeated category")
        categories[name] = {"count": _count(runs, "count"), "seconds": _count(seconds, "seconds")}
    wire: dict[str, Any] = {
        "idempotency_key": record.idempotency_key,
        "usage_key": record.usage_key,
        "tool": record.tool,
        "session_id": session,
        "usage_date": record.usage_date.isoformat(),
        "level": record.level,
        "activity_version": record.activity_version,
        "categories": {name: categories[name] for name in CATEGORIES if name in categories},
    }
    if record.thread is not None:
        if not _THREAD.match(record.thread):
            raise ActivityRecordError("thread is not an opaque id")
        wire["thread"] = record.thread
    if record.thread_kind is not None:
        if record.thread_kind not in THREAD_KINDS:
            raise ActivityRecordError("unknown thread_kind")
        wire["thread_kind"] = record.thread_kind
    for name in ("files_changed", "lines_added", "lines_removed", "subagents_spawned"):
        value = getattr(record, name)
        if value is not None:
            wire[name] = _count(value, name)
    if record.test_runs is not None:
        runs, failed = record.test_runs
        if _count(failed, "test_runs.failed") > _count(runs, "test_runs.count"):
            raise ActivityRecordError("test_runs.failed is more than test_runs.count")
        wire["test_runs"] = {"count": runs, "failed": failed}
    if record.timeline is not None:
        wire["timeline"] = _timeline(record, now)
    wire.update(_thread_fields(record))
    if reaches(record.level, NAMES):
        wire.update(_names(record))
    if reaches(record.level, COMMITS) and record.commits is not None:
        wire["commits"] = _commits(record.commits)
    behalf = record.on_behalf_of
    if behalf is not None and not _CONTROL.search(behalf) and 1 <= len(behalf) <= 255:
        wire["on_behalf_of"] = behalf
    return wire


def gate_activity_fields(wire: dict[str, Any], accepted: Collection[str]) -> dict[str, Any]:
    """*wire* without the :data:`ACTIVITY_OPTIONAL_FIELDS` not in *accepted*; *wire* itself when nothing goes."""
    drop = [name for name in ACTIVITY_OPTIONAL_FIELDS if name in wire and name not in accepted]
    if not drop:
        return wire
    return {key: value for key, value in wire.items() if key not in drop}


def _in_range(value: object, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= high


def _thread_fields(record: ActivityRecord) -> dict[str, Any]:
    """The optional fields that fit the contract; one that does not is left out."""
    out: dict[str, Any] = {}
    if record.active_seconds is not None and _in_range(record.active_seconds, MAX_ACTIVE_SECONDS):
        out["active_seconds"] = record.active_seconds
    parent = record.parent_thread
    if parent is not None and isinstance(parent, str) and _THREAD.match(parent) and parent != record.thread:
        out["parent_thread"] = parent
    if record.models is not None:
        out["models"] = _models(record.models)
    return out


def _models(models: tuple[ModelUsage, ...]) -> list[dict[str, Any]]:
    """The ``models`` items, sorted by model. An item that does not fit (or repeats a model) is left out.

    Beyond :data:`MAX_MODELS` the models with the fewest tokens are left out: their tokens are never moved
    to another model, so no item can exceed the usage records of its own model.
    """
    items: dict[str, dict[str, Any]] = {}
    totals: dict[str, int] = {}
    for usage in models:
        name = usage.model
        if not isinstance(name, str) or not 1 <= len(name) <= MAX_MODEL_NAME or _CONTROL.search(name):
            continue
        if name in items or not _in_range(usage.requests, MAX_MODEL_REQUESTS):
            continue
        numbers = {kind: getattr(usage.tokens, kind) for kind in TOKEN_CLASSES}
        if not all(_in_range(number, MAX_MODEL_TOKENS) for number in numbers.values()):
            continue
        tokens = {kind: number for kind, number in numbers.items() if number}
        items[name] = {"model": name, "requests": usage.requests, "tokens": tokens}
        totals[name] = sum(numbers.values())
    kept = sorted(items, key=lambda name: (-totals[name], name))[:MAX_MODELS]
    return [items[name] for name in sorted(kept)]


def _merge(entries: dict[str, list[int]], name: str, values: tuple[int, ...]) -> None:
    current = entries.setdefault(name, [0] * len(values))
    for index, value in enumerate(values):
        current[index] = min(MAX_COUNT, current[index] + value)


def _limited(entries: dict[str, list[int]], limit: int) -> list[tuple[str, list[int]]]:
    ordered = sorted(entries.items(), key=lambda item: (-item[1][0], item[0]))
    if len(ordered) <= limit:
        return ordered
    kept = [item for item in ordered if item[0] != OTHER][: limit - 1]
    names = {name for name, _ in kept}
    joined = [0] * len(ordered[0][1])
    for name, values in ordered:
        if name not in names:
            joined = [min(MAX_COUNT, a + b) for a, b in zip(joined, values, strict=True)]
    kept.append((OTHER, joined))
    return sorted(kept, key=lambda item: (-item[1][0], item[0]))


def _command(name: object, allowed: frozenset[str]) -> str:
    """*name* when it is an allowed command name (``git`` with an allowed verb), else ``other``."""
    if not isinstance(name, str):
        return OTHER
    program, _, verb = name.partition(" ")
    if program not in allowed or not COMMAND_NAME.match(program):
        return OTHER
    if verb and (program != "git" or verb not in GIT_VERBS):
        return OTHER
    return name


def _names(record: ActivityRecord) -> dict[str, Any]:
    """The ``names`` properties, every value checked again against the allow-lists."""
    servers: dict[str, list[int]] = {}
    for server, runs, seconds in record.mcp_servers or ():
        name = server if isinstance(server, str) and SLUG.match(server) else OTHER
        _merge(servers, name, (_count(runs, "count"), _count(seconds, "seconds")))
    commands: dict[str, list[int]] = {}
    for command, runs, failed in record.commands or ():
        if _count(failed, "failed") > _count(runs, "count"):
            raise ActivityRecordError("commands.failed is more than commands.count")
        _merge(commands, _command(command, record.allowed_commands), (runs, failed))
    files: dict[str, list[int]] = {}
    outside = _count(record.files_outside or 0, "files_outside")
    for path, edits, added, removed in record.files or ():
        safe = safe_relative_path(path)
        if safe is None:
            outside += 1
            continue
        _merge(files, safe, (_count(edits, "edits"), _count(added, "added"), _count(removed, "removed")))
    kept = sorted(files.items(), key=lambda item: (-item[1][0], item[0]))
    outside += max(0, len(kept) - MAX_FILES)
    out: dict[str, Any] = {
        "mcp_servers": [
            {"server": name, "count": v[0], "seconds": v[1]} for name, v in _limited(servers, MAX_MCP_SERVERS)
        ],
        "commands": [{"name": name, "count": v[0], "failed": v[1]} for name, v in _limited(commands, MAX_COMMANDS)],
        "files": [{"path": path, "edits": v[0], "added": v[1], "removed": v[2]} for path, v in kept[:MAX_FILES]],
        "files_outside": min(MAX_COUNT, outside),
    }
    if record.agent_type is not None:
        agent_type = record.agent_type
        out["agent_type"] = agent_type if isinstance(agent_type, str) and AGENT_TYPE.match(agent_type) else OTHER
    return out


def _commits(commits: tuple[CommitDetail, ...]) -> list[dict[str, str]]:
    """The ``commits`` property: each SHA once, at most 100, branch and subject cleaned again."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for commit in commits:
        sha = commit.sha.lower() if isinstance(commit.sha, str) else ""
        if not _SHA.match(sha) or sha in seen:
            continue
        seen.add(sha)
        item = {"sha": sha}
        branch = commit.branch
        if (
            isinstance(branch, str)
            and 1 <= len(branch) <= 255
            and not _BRANCH_UNSAFE.search(branch)
            and not looks_secret(branch)
        ):
            item["branch"] = branch
        subject = clean_subject(commit.subject)
        if subject is not None:
            item["subject"] = subject
        if isinstance(commit.committed_at, str) and _COMMITTED_AT.match(commit.committed_at):
            item["committed_at"] = commit.committed_at
        out.append(item)
        if len(out) == MAX_COMMITS:
            break
    return out
