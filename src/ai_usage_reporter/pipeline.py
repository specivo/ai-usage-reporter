"""The pipeline: discover, parse (or reuse), deduplicate, measure, bucket, enrich, serialise, send.

``collect`` turns the local logs into contract records; ``deliver`` sends them
through a sink and keeps the ledger in the state database.

**Work activity.** ``collect`` also builds one activity record per session,
thread, UTC day and issue segment (:mod:`ai_usage_reporter.work_activity`): each
tool run, active piece and spawn goes with the request owning it, so it lands
on that request's day and issue segment like its active time. A record is
anchored to the usage record of its session, day and segment with the earliest
request (``usage_key``), and built at the level the config gives the session's
repository (none at ``off``). ``deliver_activity`` sends them after the usage, to
a server that takes them, only once their usage record is in the ledger.

**Levels ``names`` and ``commits``.** Only when the config grants ``names`` or
more to some repository (and git may be run) do the adapters get a
:class:`~ai_usage_reporter.activity_names.NameDetail`; with it they keep the
allow-listed names of a tool call, and only for sessions whose repository is
granted ``names`` (an unknown repository never is). Its fingerprint is part of
the parse cache's version, so changing the levels or ``extra_commands`` parses
again and a session never keeps names a later config would not allow. Commits
are read from git (:meth:`~ai_usage_reporter.enrich.GitInfo.commit_log`) only
for a main thread's record at level ``commits``.

**Thread time, parent and usage.** Each activity record also carries its
thread's ``active_seconds``, ``parent_thread`` and ``models``
(:func:`thread_figures`, :func:`thread_parents`), sent only to a server that
lists them. They are cut from the same requests as the usage records of the
group: each usage record's ``active_seconds`` is shared out among the threads
whose requests it holds (largest remainder, so the threads of a group add up to
the usage records exactly), and a thread's ``models`` sums its own requests'
tokens, so it never exceeds the usage records of its session, day, segment and
model.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from ai_usage_reporter.activity import Span, ThreadKey, attribute_threads, deduplicate_thread_events
from ai_usage_reporter.activity_names import NameDetail, PathResolver, allowed_commands
from ai_usage_reporter.activity_record import (
    ACTIVITY_OPTIONAL_FIELDS,
    COMMITS,
    COUNTS,
    LEVELS,
    NAMES,
    OFF,
    ActivityRecord,
    ActivityRecordError,
    CommitDetail,
    ModelUsage,
    activity_key,
    gate_activity_fields,
    lowest_level,
    reaches,
    thread_hash,
)
from ai_usage_reporter.adapters import Adapter, DiscoveryContext, Registry, parse_all
from ai_usage_reporter.aggregate import Activity, aggregate
from ai_usage_reporter.config import Config
from ai_usage_reporter.dedup import resolve
from ai_usage_reporter.enrich import Enricher, GitInfo
from ai_usage_reporter.longcontext import Thresholds
from ai_usage_reporter.model import (
    SourceBusyError,
    SourceFile,
    SourceSchemaError,
    ThreadEvent,
    TokenCounts,
    UsageEvent,
)
from ai_usage_reporter.record import (
    ACTIVE_TIME_FIELDS,
    AGENT_LOG,
    OPTIONAL_FIELDS,
    ContractRecord,
    RecordError,
    canonical_json,
    gate_optional_fields,
    normalise_repo,
    opaque_session_id,
)
from ai_usage_reporter.segments import segment_issues, split_markers
from ai_usage_reporter.sinks import PENDING, Outcome, Sink
from ai_usage_reporter.sinks.specivo import KeyRefusedError, SinkError
from ai_usage_reporter.state import CONFLICT, REJECTED, SENT, FileIdentity, State
from ai_usage_reporter.state import PENDING as STATE_PENDING
from ai_usage_reporter.work_activity import GroupWork, ToolRun, summarise, summarise_names, work_by_thread

#: The contract refuses usage_date older than this many days.
DEFAULT_MAX_AGE_DAYS = 400
#: Error codes that mean "try again later" rather than "this record is wrong".
RETRYABLE_ERRORS = frozenset({"internal_error"})
#: A retry queue this long gets a warning on every push and in ``ai-usage status`` (it is never cut: cutting
#: it would lose usage). Every bucket is one row, replaced in place, so only new usage makes it grow.
QUEUE_WARN_RECORDS = 5000
EXPLICIT_HINTS = ("issue_ref", "issue_ref_source", "project_key")
#: Rejections of a record carrying an agent_log issue after which it is sent again without that issue.
#: A server that knows agent_log drops an unusable one with a warning instead; these come from older ones.
AGENT_LOG_FALLBACK_ERRORS = frozenset({"not_found", "forbidden", "attribution_invalid", "target_not_member"})
#: After a server refused issue_ref_source "agent_log", it is left out for this long, then tried again.
AGENT_LOG_RETRY_AFTER = timedelta(days=7)
AGENT_LOG_META = "agent_log_unsupported"
#: ``doctor`` shows the active time measured in this many most recent UTC days.
MEASURED_DAYS = 7


@dataclass(frozen=True, slots=True)
class Selection:
    sources: tuple[str, ...] = ()
    session: str | None = None
    since: date | None = None


@dataclass(slots=True)
class SourceReport:
    name: str
    roots: list[str] = field(default_factory=list)
    files: int = 0
    parsed: int = 0
    reused: int = 0
    lines: int = 0
    malformed_lines: int = 0
    skipped_events: int = 0
    events: int = 0
    after_dedup: int = 0
    excluded: int = 0
    failed_files: int = 0
    #: Files the tool held locked; they are read on the next run.
    busy_files: int = 0
    #: Files in a layout the adapter cannot read, with the reason (the tool's schema changed).
    schema_errors: list[str] = field(default_factory=list)
    #: What the adapter wants the person to know about the files it read.
    notes: list[str] = field(default_factory=list)
    #: Thread events read for active time (after deduplication); 0: the source measures no time.
    thread_events: int = 0
    #: Active seconds of pieces no request owns (not sent), and the active seconds of the records
    #: of the last :data:`MEASURED_DAYS` UTC days.
    unplaced_seconds: float = 0.0
    measured_seconds: float = 0.0
    #: Work activity records built, groups left out because their repository's level is off, and tool runs
    #: no request owns (not sent).
    activity_records: int = 0
    activity_off: int = 0
    activity_unplaced_runs: int = 0


@dataclass(slots=True)
class Collected:
    records: list[ContractRecord]
    reports: dict[str, SourceReport]
    too_old: int = 0
    invalid: int = 0
    #: Work activity records (``specivo.agent-activity.v1``), sent after the usage records.
    activity: list[ActivityRecord] = field(default_factory=list)
    #: How many of ``records`` (the last ones) are zeroed buckets a later split left behind.
    superseded: int = 0
    #: The key of each of today's usage records -> its group (tool, session, UTC day, segment issue), the
    #: group the activity records anchored to it describe (local only; for checks and tests).
    usage_groups: dict[str, tuple[str, str, date, str | None]] = field(default_factory=dict)

    @property
    def current_records(self) -> list[ContractRecord]:
        """``records`` without the zeroed superseded buckets: the buckets of today's collection."""
        return self.records[: len(self.records) - self.superseded]


@dataclass(frozen=True, slots=True)
class _Part:
    """A piece of a thread's work, given to the request (an index into the collected events) owning it."""

    event: int
    thread: str | None
    run: ToolRun | None = None
    piece: tuple[float, float, str | None] | None = None
    spawn: bool = False

    def moved(self, event: int) -> _Part:
        return _Part(event, self.thread, self.run, self.piece, self.spawn)


ContextFactory = Callable[[Adapter, tuple[Path, ...]], DiscoveryContext]


def default_context(adapter: Adapter, roots: tuple[Path, ...]) -> DiscoveryContext:
    return DiscoveryContext.from_environment(roots)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _excluded(cwd: str | None, prefixes: Sequence[str]) -> bool:
    if not cwd or not prefixes:
        return False
    target = _norm(cwd)
    return any(target == p or target.startswith(p.rstrip(os.sep) + os.sep) for p in prefixes)


def _parse_file(adapter: Adapter, src: Any, report: SourceReport) -> list[UsageEvent | ThreadEvent] | None:
    """The file's events, or ``None`` when it could not be read this time (it is not cached then)."""
    try:
        return list(parse_all(adapter, src))
    except SourceBusyError:
        report.busy_files += 1
        return None
    except SourceSchemaError as exc:
        report.failed_files += 1
        report.schema_errors.append(str(exc))
        return None
    except Exception:  # an adapter must not fail the run; the file is retried next time
        report.failed_files += 1
        return None


def _read_sources(
    adapter: Adapter,
    name: str,
    sources: Sequence[SourceFile],
    state: State | None,
    report: SourceReport,
    out: list[UsageEvent | ThreadEvent],
    detail: NameDetail | None = None,
) -> None:
    """Parse each source file (or reuse its cached events) into *out*.

    With *detail* the adapter may keep level ``names`` detail; the cache version then carries its
    fingerprint, so events cached under other settings are parsed again.
    """
    version = adapter.parser_version + (f"|names:{detail.fingerprint}" if detail is not None else "")
    if state is not None:
        state.forget_other_name_detail(name, version)
    for src in sources:
        src.detail = detail
        try:
            identity = FileIdentity.of(src.path, src.companions)
        except OSError:
            report.failed_files += 1
            continue
        cached = state.cached_events(src.path, identity, version) if state else None
        if cached is not None:
            report.reused += 1
            file_events = cached
        else:
            report.parsed += 1
            parsed = _parse_file(adapter, src, report)
            report.lines += src.stats.lines
            report.malformed_lines += src.stats.malformed_lines
            report.skipped_events += src.stats.skipped_events
            report.notes.extend(src.stats.notes)
            if parsed is None:
                continue
            file_events = parsed
            if state is not None:
                state.store_events(
                    src.path,
                    name,
                    identity,
                    version,
                    file_events,
                    lines=src.stats.lines,
                    malformed_lines=src.stats.malformed_lines,
                    skipped_events=src.stats.skipped_events,
                )
        out.extend(file_events)


#: The version of what adapters keep for level ``names`` (part of the detail fingerprint).
NAME_DETAIL_VERSION = 1


def name_detail(config: Config, git: GitInfo | None, excluded: Sequence[str]) -> NameDetail | None:
    """What adapters may keep for level ``names``; ``None`` when no repository is granted it or git cannot run.

    A session's repository is the one the tool logged, else the ``origin`` remote of its working directory
    (as for usage records); an unknown repository or an excluded directory never allows names.
    """
    levels = (config.activity_level, *config.activity_repos.values())
    if git is None or not any(reaches(level, NAMES) for level in levels):
        return None
    decided: dict[tuple[str | None, str | None], bool] = {}

    def allows(cwd: str | None, repo_url: str | None) -> bool:
        # Paths are resolved against the repository of cwd, so that repository decides: its own remote must
        # be known and allow names, and a logged repository URL (which may name where the session started)
        # must allow names too; the lower of the two wins.
        key = (cwd, repo_url)
        if key not in decided:
            if not cwd or _excluded(cwd, excluded):
                decided[key] = False
            else:
                repos = [git.repo_hint(cwd)]
                logged = normalise_repo(repo_url)
                if logged is not None:
                    repos.append(logged)
                decided[key] = all(
                    repo is not None and reaches(config.activity_sent_level(repo), NAMES) for repo in repos
                )
        return decided[key]

    commands = allowed_commands(config.activity_extra_commands)
    real_excluded = [os.path.normcase(os.path.realpath(p)) for p in excluded]
    settings = [
        NAME_DETAIL_VERSION,
        config.activity_level,
        list(config.activity_repos.items()),
        sorted(commands),
        sorted(excluded),
    ]
    fingerprint = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:16]
    return NameDetail(
        commands=commands,
        allows=allows,
        paths=PathResolver(git.toplevel, lambda path: _excluded(path, excluded) or _excluded(path, real_excluded)),
        fingerprint=fingerprint,
    )


def native_sources(config: Config, registry: Registry) -> tuple[str, ...]:
    """The adapters that read their tool's own logs: enabled, and not handed over to an import."""
    return tuple(n for n in registry.adapters if config.source(n).enabled and config.source(n).via == "native")


def collect(
    config: Config,
    registry: Registry,
    *,
    selection: Selection | None = None,
    state: State | None = None,
    context_for: ContextFactory = default_context,
    git: GitInfo | None = None,
    session_issues: Mapping[str, str] | None = None,
    now: datetime | None = None,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> Collected:
    now = now or datetime.now(UTC)
    selection = selection or Selection()
    thresholds = Thresholds(config.long_context)
    # A tool whose usage comes from an import ("via") is never read natively, even when asked for.
    names = tuple(
        n for n in (selection.sources or native_sources(config, registry)) if config.source(n).via == "native"
    )
    excluded = [_norm(str(Path(p).expanduser())) for p in config.exclude_paths]
    reports: dict[str, SourceReport] = {}
    events: list[UsageEvent] = []
    activity: list[Activity] = []
    markers: list[UsageEvent] = []
    parts: list[_Part] = []
    thread_types: dict[tuple[str, str, str | None], str] = {}
    parents: dict[ThreadKey, str] = {}
    detail = name_detail(config, git, excluded)
    for name in names:
        adapter = registry.get(name)
        if adapter is None:
            continue
        report = SourceReport(name=name)
        reports[name] = report
        roots = tuple(Path(r).expanduser() for r in config.source(name).roots)
        ctx = context_for(adapter, roots)
        sources = list(adapter.discover(ctx))
        report.roots = sorted({str(src.root) for src in sources})
        report.files = len(sources)
        adapter_events: list[UsageEvent | ThreadEvent] = []
        # An adapter that keeps its own reading state (Hermes's counter snapshots) gets this run's state
        # database and instant for the time of its parses, and nothing outside them.
        bind = getattr(adapter, "bind_run", None)
        if callable(bind):
            bind(state, now)
        try:
            wants_detail = detail if getattr(adapter, "work_activity", True) else None
            _read_sources(adapter, name, sources, state, report, adapter_events, wants_detail)
        finally:
            if callable(bind):
                bind(None, None)
        if state is not None:
            state.forget_missing_files(name, {str(s.path) for s in sources})
        thread_events = deduplicate_thread_events(e for e in adapter_events if isinstance(e, ThreadEvent))
        adapter_usage, adapter_markers = split_markers(e for e in adapter_events if isinstance(e, UsageEvent))
        report.events = len(adapter_usage)
        report.thread_events = len(thread_events)
        kept_indices, copy_of = resolve(adapter, adapter_usage)
        owned = _owned_pieces(thread_events, adapter_usage, copy_of, report)
        report.after_dedup = len(kept_indices)
        kept = [i for i in kept_indices if not _excluded(adapter_usage[i].cwd, excluded)]
        report.excluded = len(kept_indices) - len(kept)
        position: dict[int, int] = {}
        for index in kept:
            event = adapter_usage[index]
            position[index] = len(events)
            events.append(event)
            pieces = owned.pieces.get(index)
            measured = pieces is not None or (event.tool, event.session_id) in owned.sessions
            activity.append(tuple(pieces or ()) if measured else None)
        markers.extend(m for m in adapter_markers if not _excluded(m.cwd, excluded))
        if getattr(adapter, "work_activity", True):
            # An adapter that yields thread events for active time only (no tool categories) says so.
            parts.extend(_work_parts(thread_events, adapter_usage, copy_of, position, report, thread_types))
            parents.update(thread_parents(thread_events))
    if selection.session is not None:
        wanted = selection.session
        # A record holds a session's full totals, so naming a child session (a
        # subagent) selects the whole parent session it is folded into.
        chosen = {
            (e.tool, e.session_id)
            for e in events
            if wanted in (e.session_id, opaque_session_id(e.session_id), e.sub_session_id)
        }
        picked = [i for i, e in enumerate(events) if (e.tool, e.session_id) in chosen]
        events = [events[i] for i in picked]
        activity = [activity[i] for i in picked]
        moved = {old: new for new, old in enumerate(picked)}
        parts = [part.moved(moved[part.event]) for part in parts if part.event in moved]
    oldest = (now - timedelta(days=max_age_days - 1)).date()
    issues = segment_issues(events, markers) if config.agent_log_issues else None
    buckets = aggregate(events, thresholds, issues, activity)
    recent = (now - timedelta(days=MEASURED_DAYS - 1)).date()
    for bucket in buckets:
        if bucket.tool in reports and bucket.usage_date >= recent:
            reports[bucket.tool].measured_seconds += bucket.active_seconds
    too_old = sum(1 for b in buckets if b.usage_date < oldest)
    buckets = [b for b in buckets if b.usage_date >= oldest]
    if selection.since is not None:
        buckets = [b for b in buckets if b.usage_date >= selection.since]
    enricher = Enricher(
        config=config,
        session_issues=session_issues or {},
        git=git,
        drop_explicit=(lambda key: bool((row := state.bucket(key)) and row.drop_explicit))
        if state
        else lambda k: False,
    )
    records: list[ContractRecord] = []
    invalid = 0
    #: (tool, session, day, segment issue) -> the record of the bucket with the earliest request.
    anchors: dict[tuple[str, str, date, str | None], tuple[tuple[datetime, str], ContractRecord]] = {}
    #: The same groups -> the repositories of all their buckets (the level is the lowest of theirs).
    group_repos: dict[tuple[str, str, date, str | None], set[str | None]] = {}
    #: The same groups -> (working directory, start, end) of each bucket, where level commits looks for commits.
    group_windows: dict[tuple[str, str, date, str | None], list[tuple[str | None, datetime, datetime]]] = {}
    #: (tool, session, day, segment issue, model) of every record -> the active seconds it sends (``None``: none).
    bucket_seconds: dict[tuple[str, str, date, str | None, str], int | None] = {}
    usage_groups: dict[str, tuple[str, str, date, str | None]] = {}
    for bucket in buckets:
        record = enricher.record(bucket)
        try:
            built = record.to_wire()
        except RecordError:
            invalid += 1
            continue
        records.append(record)
        sent_seconds = built.get("active_seconds")
        bucket_seconds[(bucket.tool, bucket.session_id, bucket.usage_date, bucket.segment_issue, bucket.model)] = (
            sent_seconds if isinstance(sent_seconds, int) else None
        )
        group = (bucket.tool, bucket.session_id, bucket.usage_date, bucket.segment_issue)
        usage_groups[record.idempotency_key] = group
        rank = (bucket.started_at, bucket.model)
        if group not in anchors or rank < anchors[group][0]:
            anchors[group] = (rank, record)
        repo = (record.to_wire().get("attribution") or {}).get("repo")
        group_repos.setdefault(group, set()).add(repo if isinstance(repo, str) else None)
        group_windows.setdefault(group, []).append((bucket.cwd, bucket.started_at, bucket.ended_at))

    def commits_for(group: tuple[str, str, date, str | None]) -> tuple[CommitDetail, ...]:
        if git is None:
            return ()
        found: dict[str, CommitDetail] = {}
        for cwd, start, end in group_windows.get(group, ()):
            if cwd and not _excluded(cwd, excluded):
                for commit in git.commit_log(cwd, start, end):
                    found.setdefault(commit.sha, commit)
        return tuple(sorted(found.values(), key=lambda c: (c.committed_at or "", c.sha)))

    try:
        work = build_activity(
            config,
            parts,
            events,
            issues,
            {k: v[1] for k, v in anchors.items()},
            reports,
            now,
            group_repos,
            thread_types=thread_types,
            commits_for=commits_for,
            figures=thread_figures(events, activity, issues, bucket_seconds),
            parents=parents,
        )
    except Exception:  # work activity must never break the usage push
        work = []
        for report in reports.values():
            report.notes.append("work activity could not be summarised this time (nothing of it is sent)")
    superseded = 0
    if state is not None:
        zeroed = superseded_records(records, state)
        superseded = len(zeroed)
        records.extend(zeroed)
        work.extend(superseded_activity(work, state))
        state.commit()
    return Collected(
        records=records,
        reports=reports,
        too_old=too_old,
        invalid=invalid,
        activity=work,
        superseded=superseded,
        usage_groups=usage_groups,
    )


def _work_parts(
    thread_events: Sequence[ThreadEvent],
    usage: Sequence[UsageEvent],
    copy_of: Sequence[int | None],
    position: Mapping[int, int],
    report: SourceReport,
    thread_types: dict[tuple[str, str, str | None], str] | None = None,
) -> list[_Part]:
    """The runs, pieces and spawns of every thread, each given to the collected event that owns it.

    As with active time, a part owned by a request dropped as a copy goes with the copy that is counted,
    and a part of a request that is not collected (excluded, or its copy is missing) is left out.
    """
    out: list[_Part] = []
    try:
        threads = work_by_thread(thread_events, usage)
    except Exception:  # work activity must never break the usage push
        report.notes.append("work activity could not be summarised this time (nothing of it is sent)")
        return out
    for (tool, session, thread), work in threads:
        report.activity_unplaced_runs += work.unplaced_runs
        if thread_types is not None and work.agent_type is not None and thread is not None:
            thread_types[(tool, session, thread)] = work.agent_type

        def collected(index: int) -> int | None:
            target = copy_of[index]
            return position.get(target) if target is not None else None

        for index, run in work.runs:
            if (event := collected(index)) is not None:
                out.append(_Part(event, thread, run=run))
        for index, start, end, label in work.pieces:
            if (event := collected(index)) is not None:
                out.append(_Part(event, thread, piece=(start, end, label)))
        for index in work.spawns:
            if (event := collected(index)) is not None:
                out.append(_Part(event, thread, spawn=True))
    return out


def build_activity(
    config: Config,
    parts: Sequence[_Part],
    events: Sequence[UsageEvent],
    issues: Sequence[str | None] | None,
    anchors: Mapping[tuple[str, str, date, str | None], ContractRecord],
    reports: Mapping[str, SourceReport],
    now: datetime,
    group_repos: Mapping[tuple[str, str, date, str | None], set[str | None]] | None = None,
    *,
    thread_types: Mapping[tuple[str, str, str | None], str] | None = None,
    commits_for: Callable[[tuple[str, str, date, str | None]], tuple[CommitDetail, ...]] | None = None,
    figures: Mapping[tuple[str, str, str | None, date, str | None], ThreadFigures] | None = None,
    parents: Mapping[ThreadKey, str] | None = None,
) -> list[ActivityRecord]:
    """One activity record per session, thread, UTC day and issue segment that has work and an anchor record.

    At level ``names`` the record also carries the group's allow-listed names (only what the adapters
    kept), at level ``commits`` a main thread's record also the commits *commits_for* finds for its group.
    Every record carries its thread's *figures* (active seconds and usage by model) and the hash of the
    thread its *parents* name (every record of the thread names the same one).
    """
    groups: dict[tuple[str, str, str | None, date, str | None], GroupWork] = {}
    for part in parts:
        event = events[part.event]
        day = event.timestamp.astimezone(UTC).date()
        issue = issues[part.event] if issues is not None else None
        group = groups.setdefault((event.tool, event.session_id, part.thread, day, issue), GroupWork())
        if part.run is not None:
            group.runs.append(part.run)
        if part.piece is not None:
            group.pieces.append(part.piece)
        group.spawns += int(part.spawn)
    out: list[ActivityRecord] = []
    for (tool, session, thread, day, issue), group in sorted(
        groups.items(), key=lambda item: (item[0][3], item[0][0], item[0][1], item[0][2] or "", item[0][4] or "")
    ):
        anchor = anchors.get((tool, session, day, issue))
        if anchor is None:
            continue  # its usage is not reported (too old, before --since, or not expressible)
        # The work may span every bucket of the group (other models, other folders): the lowest level wins.
        repos = (group_repos or {}).get((tool, session, day, issue))
        if not repos:
            anchor_repo = (anchor.to_wire().get("attribution") or {}).get("repo")
            repos = {anchor_repo if isinstance(anchor_repo, str) else None}
        level = lowest_level(*(config.activity_sent_level(repo) for repo in repos))
        report = reports.get(tool)
        if level == OFF:
            if report is not None:
                report.activity_off += 1
            continue
        wire_session = anchor.session_id or session
        thread_id = thread_hash(tool, wire_session, thread) if thread is not None else None
        parent = (parents or {}).get((tool, session, thread)) if thread is not None else None
        figure = (figures or {}).get((tool, session, thread, day, issue))
        start = datetime(day.year, day.month, day.day, tzinfo=UTC)
        window = ((start - timedelta(days=1)).timestamp(), min(start + timedelta(days=2), now).timestamp())
        summary = summarise(group, window)
        named: dict[str, Any] = {}
        if reaches(level, NAMES):
            names = summarise_names(group)
            named = {
                "mcp_servers": names.mcp_servers,
                "commands": names.commands,
                "files": names.files,
                "files_outside": names.files_outside,
                "agent_type": (thread_types or {}).get((tool, session, thread)) if thread is not None else None,
            }
            if reaches(level, COMMITS) and thread is None:
                named["commits"] = commits_for((tool, session, day, issue)) if commits_for is not None else ()
        record = ActivityRecord(
            idempotency_key=activity_key(tool, wire_session, thread_id, day, issue),
            usage_key=anchor.idempotency_key,
            tool=tool,
            session_id=wire_session,
            usage_date=day,
            level=level,
            categories=summary.categories,
            thread=thread_id,
            thread_kind="subagent" if thread is not None else "main",
            files_changed=summary.files_changed,
            lines_added=summary.lines_added,
            lines_removed=summary.lines_removed,
            subagents_spawned=summary.subagents_spawned,
            test_runs=(summary.test_runs, summary.test_failed),
            timeline=summary.timeline,
            on_behalf_of=config.on_behalf_of,
            allowed_commands=allowed_commands(config.activity_extra_commands),
            active_seconds=figure.active_seconds if figure is not None else None,
            parent_thread=thread_hash(tool, wire_session, parent) if parent is not None else None,
            models=figure.models if figure is not None else (),
            **named,
        )
        try:
            record.to_wire()
        except ActivityRecordError:
            continue
        if report is not None:
            report.activity_records += 1
        out.append(record)
    return out


@dataclass(frozen=True, slots=True)
class ThreadFigures:
    """A thread's share of its group's usage records: active seconds (``None``: not measured) and usage by model."""

    active_seconds: int | None
    models: tuple[ModelUsage, ...]


def apportion(total: int, shares: Mapping[Any, float]) -> dict[Any, int]:
    """*total* whole seconds shared out in proportion to *shares*, largest remainder first; the parts add up to it."""
    keys = sorted(shares, key=lambda key: str(key))
    whole = sum(max(0.0, shares[key]) for key in keys)
    if not keys:
        return {}
    if whole <= 0:
        # Nothing to go by (the usage record's seconds are 0 as well, unless floats disagree): the first takes it.
        return {key: (total if index == 0 else 0) for index, key in enumerate(keys)}
    exact = {key: max(0.0, shares[key]) * total / whole for key in keys}
    out = {key: math.floor(value) for key, value in exact.items()}
    rest = total - sum(out.values())
    for key in sorted(keys, key=lambda key: (-(exact[key] - out[key]), str(key)))[: max(0, rest)]:
        out[key] += 1
    if rest < 0 or sum(out.values()) != total:  # pragma: no cover - float rounding only
        largest = max(keys, key=lambda key: (out[key], str(key)))
        out[largest] += total - sum(out.values())
    return out


def thread_figures(
    events: Sequence[UsageEvent],
    activity: Sequence[Sequence[Span] | None],
    issues: Sequence[str | None] | None,
    bucket_seconds: Mapping[tuple[str, str, date, str | None, str], int | None],
) -> dict[tuple[str, str, str | None, date, str | None], ThreadFigures]:
    """Each thread's figures in each group (session, thread, UTC day, issue segment), cut from the usage records.

    Only requests of a usage record that is sent count (*bucket_seconds* names them). A record's
    ``active_seconds`` is shared out among its threads by the active time their requests own; its tokens
    and requests are each request's own.
    """
    shares: defaultdict[tuple[str, str, date, str | None, str], dict[str | None, float]] = defaultdict(dict)
    usage: defaultdict[tuple[str, str, str | None, date, str | None], dict[str, tuple[int, TokenCounts]]] = defaultdict(
        dict
    )
    for index, event in enumerate(events):
        day = event.timestamp.astimezone(UTC).date()
        issue = issues[index] if issues is not None else None
        bucket = (event.tool, event.session_id, day, issue, event.model)
        if bucket not in bucket_seconds:
            continue
        thread = event.thread_id
        owned = activity[index]
        if owned is not None:
            by_thread = shares[bucket]
            by_thread[thread] = by_thread.get(thread, 0.0) + sum(end - start for start, end in owned)
        models = usage[(event.tool, event.session_id, thread, day, issue)]
        requests, tokens = models.get(event.model, (0, TokenCounts()))
        models[event.model] = (requests + max(0, event.requests), tokens + event.tokens)
    seconds: dict[tuple[str, str, str | None, date, str | None], int] = {}
    #: Threads with requests in a usage record that sends no seconds: their time would be partial, so none.
    partial: set[tuple[str, str, str | None, date, str | None]] = set()
    for index, event in enumerate(events):
        day = event.timestamp.astimezone(UTC).date()
        issue = issues[index] if issues is not None else None
        bucket = (event.tool, event.session_id, day, issue, event.model)
        if bucket in bucket_seconds and bucket_seconds[bucket] is None:
            partial.add((event.tool, event.session_id, event.thread_id, day, issue))
    for (tool, session, day, issue, model), by_thread in shares.items():
        total = bucket_seconds[(tool, session, day, issue, model)]
        if total is None:
            continue
        for thread, part in apportion(total, by_thread).items():
            key = (tool, session, thread, day, issue)
            seconds[key] = seconds.get(key, 0) + part
    return {
        key: ThreadFigures(
            active_seconds=None if key in partial else seconds.get(key),
            models=tuple(
                ModelUsage(model=model, requests=requests, tokens=tokens)
                for model, (requests, tokens) in sorted(models.items())
            ),
        )
        for key, models in usage.items()
    }


def thread_parents(thread_events: Sequence[ThreadEvent]) -> dict[ThreadKey, str]:
    """The thread that started each subagent thread, where that was another subagent (local ids).

    A subagent call's result naming the thread it started (``child_thread``) decides; else what the
    thread's own lines say (``parent_thread``). A thread the main thread started has no entry.
    """
    started: dict[ThreadKey, tuple[datetime, str | None]] = {}
    stated: dict[ThreadKey, str] = {}
    for event in thread_events:
        if event.thread_id is not None and event.parent_thread:
            stated.setdefault((event.tool, event.session_id, event.thread_id), event.parent_thread)
        if event.child_thread:
            child = (event.tool, event.session_id, event.child_thread)
            if child not in started or event.timestamp < started[child][0]:
                started[child] = (event.timestamp, event.thread_id)
    out: dict[ThreadKey, str] = {}
    for key in {*started, *stated}:
        parent = started[key][1] if key in started else stated[key]
        if key[2] is not None and parent is not None and parent != key[2]:
            out[key] = parent
    return out


def superseded_activity(records: Sequence[ActivityRecord], state: State) -> list[ActivityRecord]:
    """Empty summaries for activity records sent earlier that today's groups no longer have.

    Like :func:`superseded_records`: when a session's issue split changes, a group sent before can be
    left without work; it is sent again empty, so Specivo does not keep its old counts. Only groups of
    a session and day present in *records* are looked at (a session held at ``off`` is never touched).
    """
    current = {r.idempotency_key for r in records}
    days = {(r.tool, r.session_id, r.usage_date.isoformat()) for r in records}
    #: The parent today's records give each thread: a cleared record sends the same (the newest record decides).
    parents = {(r.tool, r.session_id, r.thread): r.parent_thread for r in records if r.thread is not None}
    out: list[ActivityRecord] = []
    for row in state.activities(SENT):
        if row.idempotency_key in current or (row.tool, row.session_id, row.usage_date) not in days:
            continue
        try:
            day = date.fromisoformat(row.usage_date)
        except ValueError:
            continue
        payload = row.payload
        thread = payload.get("thread")
        kind = payload.get("thread_kind")
        behalf = payload.get("on_behalf_of")
        parent = payload.get("parent_thread")
        if isinstance(thread, str) and (row.tool, row.session_id, thread) in parents:
            parent = parents[(row.tool, row.session_id, thread)]
        out.append(
            ActivityRecord(
                idempotency_key=row.idempotency_key,
                usage_key=row.usage_key,
                tool=row.tool,
                session_id=row.session_id,
                usage_date=day,
                thread=thread if isinstance(thread, str) else None,
                thread_kind=kind if isinstance(kind, str) else None,
                files_changed=0,
                lines_added=0,
                lines_removed=0,
                subagents_spawned=0,
                test_runs=(0, 0),
                timeline=(),
                on_behalf_of=behalf if isinstance(behalf, str) else None,
                # Cleared like the counts; the parent stays, since the thread's newest record decides it.
                active_seconds=0 if "active_seconds" in payload else None,
                parent_thread=parent if isinstance(parent, str) else None,
                models=() if "models" in payload else None,
            )
        )
    return out


@dataclass(slots=True)
class _Owned:
    #: Index of a kept usage event -> the pieces it owns.
    pieces: dict[int, list[Span]] = field(default_factory=dict)
    #: The sessions (tool, session id) whose time was measured.
    sessions: set[tuple[str, str]] = field(default_factory=set)


def _owned_pieces(
    thread_events: Sequence[ThreadEvent],
    usage: Sequence[UsageEvent],
    copy_of: Sequence[int | None],
    report: SourceReport,
) -> _Owned:
    """The active time pieces of every thread, given to the kept copy of the request that owns each.

    A piece owned by a request dropped as a copy goes with the copy that is
    counted, wherever its tokens go; a request whose counted copy is not among
    the events takes its pieces with it.
    """
    owned = attribute_threads(thread_events, usage)
    result = _Owned(sessions=owned.measured_sessions)
    report.unplaced_seconds += sum(owned.unplaced.values())
    for index, pieces in owned.pieces.items():
        target = copy_of[index]
        if target is not None:
            result.pieces.setdefault(target, []).extend(pieces)
    return result


def superseded_records(records: Sequence[ContractRecord], state: State) -> list[ContractRecord]:
    """Zero totals for buckets sent earlier that today's segments no longer have.

    A session/model/day's usage is split among its segment buckets. When the
    split changes (the agent's first mark moved earlier usage to its issue, or
    ``agent_log_issues`` was switched off), a key sent before can be left
    without usage. Its entry in Specivo would still hold the old totals and be
    counted twice, so it is sent again with no tokens. Only buckets of a
    session/model/day present in *records* are looked at.
    """
    current = {r.idempotency_key for r in records}
    groups = {
        (r.tool, opaque_session_id(r.session_id), r.model, r.usage_date.isoformat()) for r in records if r.session_id
    }
    out: list[ContractRecord] = []
    for row in state.buckets():
        if row.idempotency_key in current or row.status not in (SENT, CONFLICT, STATE_PENDING):
            continue
        if (row.tool, row.session_id, row.model, row.usage_date) not in groups:
            continue
        payload = row.payload
        try:
            day = date.fromisoformat(row.usage_date)
        except ValueError:
            continue
        out.append(
            ContractRecord(
                idempotency_key=row.idempotency_key,
                tool=row.tool,
                model=row.model,
                usage_date=day,
                tokens=TokenCounts(),
                tool_version=payload.get("tool_version"),
                provider=payload.get("provider"),
                session_id=row.session_id,
                on_behalf_of=payload.get("on_behalf_of"),
                # The session's context stays as it was sent, so zeroing changes only the totals.
                parent_session_id=payload.get("parent_session_id"),
                unattended=payload.get("unattended") is True,
                profile=payload.get("profile"),
                route=payload.get("route"),
                # A bucket sent with active time is cleared to zero time, like its tokens.
                **_zero_active_time(payload),
            )
        )
    return out


def _zero_active_time(payload: Mapping[str, Any]) -> dict[str, Any]:
    version = payload.get("active_time_version")
    if not all(name in payload for name in ACTIVE_TIME_FIELDS) or not isinstance(version, int):
        return {}
    return {"active_time_version": version, "active_seconds": 0, "active_spans": ()}


@dataclass(slots=True)
class DeliverySummary:
    records: int = 0
    skipped_unchanged: int = 0
    skipped_final: int = 0
    retried_from_queue: int = 0
    sent: int = 0
    statuses: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)
    warnings: Counter[str] = field(default_factory=Counter)
    conflicts_resent: int = 0
    #: Records sent again without their agent_log issue after a rejection.
    agent_log_resent: int = 0
    #: Records sent without their agent_log issue because the server does not take it.
    agent_log_left_out: int = 0
    #: Records sent again without their active time after the server refused it.
    active_time_resent: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "records": self.records,
            "skipped_unchanged": self.skipped_unchanged,
            "skipped_final": self.skipped_final,
            "retried_from_queue": self.retried_from_queue,
            "sent": self.sent,
            "statuses": dict(self.statuses),
            "errors": dict(self.errors),
            "warnings": dict(self.warnings),
            "conflicts_resent": self.conflicts_resent,
            "agent_log_resent": self.agent_log_resent,
            "agent_log_left_out": self.agent_log_left_out,
            "active_time_resent": self.active_time_resent,
        }


def payload_hash(wire: Mapping[str, Any]) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(wire).encode()).hexdigest()


def strip_explicit(wire: Mapping[str, Any]) -> dict[str, Any]:
    """The record without the explicit hints the server refused to apply on a replay."""
    out = dict(wire)
    attribution = dict(out.get("attribution") or {})
    for key in EXPLICIT_HINTS:
        attribution.pop(key, None)
    if attribution:
        out["attribution"] = attribution
    else:
        out.pop("attribution", None)
    return out


def has_agent_log_issue(wire: Mapping[str, Any]) -> bool:
    attribution = wire.get("attribution")
    return isinstance(attribution, Mapping) and attribution.get("issue_ref_source") == AGENT_LOG


def strip_agent_log(wire: Mapping[str, Any]) -> dict[str, Any]:
    """The record without an issue read from the agent's log; every other hint stays."""
    out = dict(wire)
    if not has_agent_log_issue(out):
        return out
    attribution = {k: v for k, v in out["attribution"].items() if k not in ("issue_ref", "issue_ref_source")}
    if attribution:
        out["attribution"] = attribution
    else:
        out.pop("attribution", None)
    return out


def refuses_agent_log_source(outcome: Outcome) -> bool:
    """The server does not know issue_ref_source "agent_log" (a server older than the value)."""
    if outcome.status != "rejected" or outcome.error_code != "invalid_record":
        return False
    return "issue_ref_source" in f"{outcome.error_field or ''} {outcome.error_message or ''}"


def has_active_time(wire: Mapping[str, Any]) -> bool:
    return any(name in wire for name in ACTIVE_TIME_FIELDS)


def strip_active_time(wire: Mapping[str, Any]) -> dict[str, Any]:
    """The record without its measured active time; everything else stays."""
    return {key: value for key, value in wire.items() if key not in ACTIVE_TIME_FIELDS}


def refuses_active_time(outcome: Outcome) -> bool:
    """The server rejected the record because of one of the active time fields."""
    return (
        outcome.status == "rejected"
        and outcome.error_code == "invalid_record"
        and (outcome.error_field or "").startswith("active_")
    )


def _agent_log_fallback(outcome: Outcome) -> bool:
    return refuses_agent_log_source(outcome) or (
        outcome.status == "rejected" and outcome.error_code in AGENT_LOG_FALLBACK_ERRORS
    )


def _agent_log_unsupported(sink: Sink, state: State | None, now: datetime) -> bool:
    """Whether to leave agent_log issues out: the server says it does not take them, or refused them lately."""
    check = getattr(sink, "supports_issue_ref_source", None)
    if callable(check):
        answer = check(AGENT_LOG)
        if answer is not None:
            return not answer
    if state is None:
        return False
    raw = state.meta(AGENT_LOG_META)
    if not raw:
        return False
    try:
        memo = json.loads(raw)
        until = datetime.fromisoformat(memo["until"])
    except (ValueError, KeyError, TypeError):
        return False
    return memo.get("url") == getattr(sink, "url", None) and now < until


def _agent_log_supported(sink: Sink) -> bool:
    """Whether the server says it takes agent_log issues (it lists the value in its info)."""
    check = getattr(sink, "supports_issue_ref_source", None)
    return bool(callable(check) and check(AGENT_LOG))


def _remember_agent_log_refused(sink: Sink, state: State, now: datetime) -> None:
    memo = {"url": getattr(sink, "url", None), "until": (now + AGENT_LOG_RETRY_AFTER).isoformat()}
    state.set_meta(AGENT_LOG_META, json.dumps(memo))


#: State meta key: the optional record fields the server accepted at the last push.
ACCEPTED_FIELDS_META = "accepted_optional_fields"


def gate_like_last_push(wires: Sequence[dict[str, Any]], state: State) -> list[dict[str, Any]]:
    """*wires* without the optional fields the server did not accept at the last push (all kept before one)."""
    raw = state.meta(ACCEPTED_FIELDS_META)
    if not raw:
        return list(wires)
    try:
        fields = frozenset(json.loads(raw))
    except (ValueError, TypeError):
        return list(wires)
    return [gate_optional_fields(w, fields) for w in wires]


def select_to_send(
    wires: Sequence[dict[str, Any]],
    ledger: State,
    summary: DeliverySummary,
    *,
    built: Mapping[str, str] | None = None,
    upgrade: bool = False,
    retry_rejected: bool = False,
    include_queue: bool = True,
    queue_tools: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """The records a push sends: new or changed ones, then the queue; counts what it skips in *summary*.

    A record whose bucket was sent (or conflicted) with the same payload is
    unchanged; one the server refused for good is skipped unless
    *retry_rejected*. With *include_queue*, records waiting in the queue (of
    *queue_tools*, when given) follow. *built* maps a key to the hash of the
    record as built, when what is sent is a reduced copy; with *upgrade*, a
    record carrying an agent_log issue goes again when the sent copy had none.
    ``show-payload`` and ``push --dry-run`` call this on a scratch copy of the
    state, so they show what a push would send.
    """
    built = built or {}
    to_send: list[dict[str, Any]] = []
    current = set()
    for wire in wires:
        key = wire["idempotency_key"]
        current.add(key)
        row = ledger.bucket(key)
        same = row is not None and row.payload_hash in (payload_hash(wire), built.get(key))
        if same and row is not None and upgrade and has_agent_log_issue(wire):
            same = has_agent_log_issue(row.payload)
        if row is not None and same and row.status in (SENT, CONFLICT):
            summary.skipped_unchanged += 1
            continue
        if row is not None and row.status == REJECTED and not retry_rejected:
            summary.skipped_final += 1
            continue
        to_send.append(wire)
    if include_queue:
        for row in ledger.buckets(STATE_PENDING):
            if row.idempotency_key in current or (queue_tools and row.tool not in queue_tools):
                continue
            to_send.append(row.payload)
            summary.retried_from_queue += 1
    return to_send


def deliver(
    records: Sequence[ContractRecord],
    sink: Sink,
    state: State | None,
    *,
    retry_rejected: bool = False,
    include_queue: bool = True,
    queue_tools: Sequence[str] = (),
) -> DeliverySummary:
    """Send the new or changed records and the retry queue, and record every outcome in the ledger.

    When the server refuses the key (``401``/``403``), every record of the push it did not settle stays
    in the retry queue as pending, with the server's error code, and :class:`KeyRefusedError` is raised
    again with ``queued`` set: nothing is lost while the key is refused, however long the tool keeps its logs.
    """
    summary = DeliverySummary(records=len(records))
    ledger = state if (state is not None and sink.records_state) else None
    progress = _Progress()
    try:
        return _deliver(
            records,
            sink,
            state,
            ledger,
            summary,
            progress,
            retry_rejected=retry_rejected,
            include_queue=include_queue,
            queue_tools=queue_tools,
        )
    except KeyRefusedError as exc:
        if ledger is not None:
            _queue_refused(
                exc,
                ledger,
                summary,
                progress,
                retry_rejected=retry_rejected,
                include_queue=include_queue,
                queue_tools=queue_tools,
            )
            ledger.commit()
            exc.queued = ledger.queue_size()[0]
        raise


@dataclass(slots=True)
class _Progress:
    """How far a push got, so that a refused key leaves every record it did not settle in the queue."""

    #: The records as built (before the server's answers changed them).
    wires: list[dict[str, Any]] = field(default_factory=list)
    #: The records selected to send; ``None`` while not selected yet.
    to_send: list[dict[str, Any]] | None = None
    #: The hash of each record as built, when what is sent is a reduced copy.
    built: dict[str, str] = field(default_factory=dict)
    #: The send in progress: the records it sends by key, the hashes to store for them, and drop_explicit.
    stage: tuple[dict[str, dict[str, Any]], Mapping[str, str], bool | None] | None = None
    #: Keys stored on the server or refused for good in this push.
    settled: set[str] = field(default_factory=set)

    def begin(self, wires: Sequence[dict[str, Any]], hashes: Mapping[str, str], drop_explicit: bool | None) -> None:
        self.stage = ({w["idempotency_key"]: w for w in wires}, hashes, drop_explicit)

    def settle(self, outcomes: Sequence[Outcome]) -> None:
        self.settled.update(o.idempotency_key for o in outcomes if settles(o))


def settles(outcome: Outcome) -> bool:
    """Whether the outcome is final for this push: stored on the server, or refused for good."""
    return outcome.accepted or (
        outcome.status == "rejected"
        and outcome.error_code not in RETRYABLE_ERRORS
        and outcome.error_code != "attribution_conflict"
    )


def _queue_refused(
    exc: KeyRefusedError,
    ledger: State,
    summary: DeliverySummary,
    progress: _Progress,
    *,
    retry_rejected: bool,
    include_queue: bool,
    queue_tools: Sequence[str],
) -> None:
    """Keep every record of the push the server did not settle as pending, with the refusal's code.

    The queued records of the push take the code too, so ``ai-usage status`` shows why they wait.

    The records go out from their stored payload on the first push after the key works again, even when
    the tool's logs are gone by then; the idempotency key keeps that delivery to one entry per bucket.
    """
    candidates = progress.to_send
    built = progress.built
    if candidates is None:
        # Refused before the records were selected (the server info): select them now, offline.
        candidates = select_to_send(
            gate_like_last_push(progress.wires, ledger),
            ledger,
            DeliverySummary(),
            built=built,
            retry_rejected=retry_rejected,
            include_queue=include_queue,
            queue_tools=queue_tools,
        )
    stage_wires: dict[str, dict[str, Any]] = {}
    stage_hashes: Mapping[str, str] = {}
    drop_explicit: bool | None = None
    if progress.stage is not None:
        # Refused in the middle of a send: keep what the server settled in the batches before.
        stage_wires, stage_hashes, drop_explicit = progress.stage
        final = [o for o in exc.outcomes if settles(o)]
        _record(final, list(stage_wires.values()), ledger, summary, hashes=stage_hashes, drop_explicit=drop_explicit)
        progress.settle(final)
    queued = 0
    for wire in candidates:
        key = wire["idempotency_key"]
        if key in progress.settled:
            continue
        explicit: bool | None = None
        if key in stage_wires:
            # What the refused send carried (without agent_log, active time or explicit hints).
            wire, explicit = stage_wires[key], drop_explicit
            digest = stage_hashes.get(key) or payload_hash(wire)
        else:
            digest = built.get(key) or payload_hash(wire)
        ledger.save_bucket(
            wire,
            digest,
            STATE_PENDING,
            error_code=exc.code,
            drop_explicit=explicit,
            # Nothing was posted when the key was refused before the records were selected.
            count_attempt=progress.to_send is not None,
        )
        queued += 1
    summary.statuses[PENDING] += queued
    summary.errors[exc.code] += queued


def _deliver(
    records: Sequence[ContractRecord],
    sink: Sink,
    state: State | None,
    ledger: State | None,
    summary: DeliverySummary,
    progress: _Progress,
    *,
    retry_rejected: bool,
    include_queue: bool,
    queue_tools: Sequence[str],
) -> DeliverySummary:
    wires = [r.to_wire() for r in records]
    progress.wires = wires
    accepted = getattr(sink, "accepted_optional_fields", None)
    if callable(accepted) and any(name in w for w in wires for name in OPTIONAL_FIELDS):
        # Before hashing: a bucket sent without them goes again once the server lists them.
        fields = accepted()
        wires = [gate_optional_fields(w, fields) for w in wires]
        if state is not None and sink.records_state:
            # So that show-payload and push --dry-run, which stay offline, gate the same way.
            state.set_meta(ACCEPTED_FIELDS_META, json.dumps(sorted(fields)))
        progress.wires = wires
    now = datetime.now(UTC)
    #: The hash of each record as built, when what is sent differs from it.
    built: dict[str, str] = progress.built
    if ledger is not None and any(has_agent_log_issue(w) for w in wires) and _agent_log_unsupported(sink, ledger, now):
        # The server does not take agent_log issues: the records go without them.
        summary.agent_log_left_out = sum(1 for w in wires if has_agent_log_issue(w))
        built.update({w["idempotency_key"]: payload_hash(w) for w in wires if has_agent_log_issue(w)})
        wires = [strip_agent_log(w) for w in wires]
        progress.wires = wires
    if ledger is None:
        to_send = wires
    else:
        # A record sent without its agent_log issue (to a server that did not take them) goes again
        # with the issue once the server says it takes them, even if the bucket did not change.
        to_send = select_to_send(
            wires,
            ledger,
            summary,
            built=built,
            upgrade=not built and _agent_log_supported(sink),
            retry_rejected=retry_rejected,
            include_queue=include_queue,
            queue_tools=queue_tools,
        )
    progress.to_send = to_send
    progress.begin(to_send, built, None)
    summary.sent = len(to_send)
    outcomes = sink.send(to_send) if to_send else []
    fallback: list[dict[str, Any]] = []
    untimed: list[dict[str, Any]] = []
    if ledger is not None:
        by_key = {w["idempotency_key"]: w for w in to_send}
        kept: list[Outcome] = []
        for outcome in outcomes:
            sent = by_key.get(outcome.idempotency_key)
            if sent is not None and has_agent_log_issue(sent) and _agent_log_fallback(outcome):
                fallback.append(sent)
                if refuses_agent_log_source(outcome):
                    _remember_agent_log_refused(sink, ledger, now)
            elif sent is not None and has_active_time(sent) and refuses_active_time(outcome):
                untimed.append(sent)
            else:
                kept.append(outcome)
        outcomes = kept
    conflicts = _record(outcomes, to_send, ledger, summary, hashes=built)
    progress.settle(outcomes)
    if fallback and ledger is not None:
        # Send once more without the issue read from the agent's log; the ledger keeps the hash of the
        # record as built, so an unchanged bucket is not sent twice on the next push.
        stripped = [strip_agent_log(w) for w in fallback]
        summary.agent_log_resent = len(stripped)
        hashes = {w["idempotency_key"]: payload_hash(w) for w in fallback}
        progress.begin(stripped, hashes, None)
        again = sink.send(stripped)
        for outcome in again:
            outcome.warnings = [*outcome.warnings, "agent_log_dropped"]
        conflicts.extend(_record(again, stripped, ledger, summary, hashes=hashes))
        progress.settle(again)
    if untimed and ledger is not None:
        # The server refused the measured time (a clock ahead of the server's, a stricter rule): the tokens
        # still go, without the three fields. The ledger keeps the hash of the record as built, so the bucket
        # is tried with its time again only when it changes.
        stripped = [strip_active_time(w) for w in untimed]
        summary.active_time_resent = len(stripped)
        hashes = {w["idempotency_key"]: payload_hash(w) for w in untimed}
        progress.begin(stripped, hashes, None)
        again = sink.send(stripped)
        for outcome in again:
            outcome.warnings = [*outcome.warnings, "active_time_dropped"]
        conflicts.extend(_record(again, stripped, ledger, summary, hashes=hashes))
        progress.settle(again)
    if conflicts and ledger is not None:
        # Send once more without the explicit hints the stored entry contradicts.
        stripped = [strip_explicit(w) for w in conflicts]
        summary.conflicts_resent = len(stripped)
        progress.begin(stripped, {}, True)
        again = sink.send(stripped)
        for wire, outcome in zip(stripped, again, strict=False):
            outcome.warnings = [*outcome.warnings, "attribution_conflict"]
            if outcome.status == "rejected" and outcome.error_code == "attribution_conflict":
                ledger.save_bucket(
                    wire,
                    payload_hash(wire),
                    CONFLICT,
                    error_code=outcome.error_code,
                    error_message=outcome.error_message,
                    drop_explicit=True,
                )
                summary.errors[outcome.error_code] += 1
                continue
            _record([outcome], [wire], ledger, summary, drop_explicit=True)
            progress.settle([outcome])
    if ledger is not None:
        ledger.commit()
    return summary


def _record(
    outcomes: Sequence[Outcome],
    wires: Sequence[dict[str, Any]],
    ledger: State | None,
    summary: DeliverySummary,
    *,
    drop_explicit: bool | None = None,
    hashes: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Count the outcomes and save them in the ledger; return the wires refused with attribution_conflict.

    *hashes* replaces the payload hash saved for a key: the hash of the record as
    built, when what was sent is a reduced copy of it.
    """
    conflicts: list[dict[str, Any]] = []
    by_key = {w["idempotency_key"]: w for w in wires}
    for outcome in outcomes:
        summary.statuses[outcome.status] += 1
        for code in outcome.warnings:
            summary.warnings[code] += 1
        if outcome.error_code and outcome.status not in ("created", "updated", "unchanged"):
            summary.errors[outcome.error_code] += 1
        wire = by_key.get(outcome.idempotency_key)
        if ledger is None or wire is None:
            continue
        digest = (hashes or {}).get(outcome.idempotency_key) or payload_hash(wire)
        if outcome.accepted:
            ledger.save_bucket(
                wire, digest, SENT, warnings=outcome.warnings, entry_id=outcome.entry_id, drop_explicit=drop_explicit
            )
        elif outcome.status == PENDING or outcome.error_code in RETRYABLE_ERRORS:
            ledger.save_bucket(wire, digest, STATE_PENDING, error_code=outcome.error_code)
        elif outcome.error_code == "attribution_conflict":
            ledger.save_bucket(
                wire,
                digest,
                CONFLICT,
                error_code=outcome.error_code,
                error_message=outcome.error_message,
                drop_explicit=True,
            )
            conflicts.append(wire)
        else:
            ledger.save_bucket(
                wire, digest, REJECTED, error_code=outcome.error_code, error_message=outcome.error_message
            )
    return conflicts


# -- work activity delivery ----------------------------------------------------------------------------

#: Activity errors after which the record is sent again on a later push.
ACTIVITY_RETRY_ERRORS = frozenset({"usage_not_found", "internal_error"})
#: Refusals that settle a record: the server no longer keeps work activity of that day, so sending it again
#: never helps. The record is stored as sent and counted as a warning, not an error.
ACTIVITY_SETTLED_ERRORS = frozenset({"expired"})
#: State meta key: whether the server took work activity at the last push (so previews show what a push sends).
ACTIVITY_SUPPORTED_META = "activity_supported"


def activity_known_levels(state: State) -> list[str] | None:
    """The levels the server took at the last push (``None``: not known)."""
    raw = state.meta(ACTIVITY_SUPPORTED_META)
    try:
        levels = json.loads(raw).get("levels") if raw is not None else None
    except (ValueError, AttributeError):
        return None
    return [str(level) for level in levels] if isinstance(levels, list) else None


def activity_known_fields(state: State) -> frozenset[str] | None:
    """The optional activity fields the server listed at the last push (``None``: no push asked it yet).

    A server asked by an older reporter, which did not remember them, counts as listing none.
    """
    raw = state.meta(ACTIVITY_SUPPORTED_META)
    try:
        memo = json.loads(raw) if raw is not None else None
    except ValueError:
        return None
    if not isinstance(memo, dict):
        return None
    listed = memo.get("optional_fields")
    return frozenset(str(name) for name in listed) if isinstance(listed, list) else frozenset()


def gate_activity_like_last_push(wires: Sequence[dict[str, Any]], state: State) -> list[dict[str, Any]]:
    """*wires* without the optional fields the server did not list at the last push (all kept before one)."""
    fields = activity_known_fields(state)
    return list(wires) if fields is None else [gate_activity_fields(w, fields) for w in wires]


def refuses_models(outcome: Outcome) -> bool:
    """Whether the server refused a record for its ``models`` (the totals rule, or a model it does not take)."""
    return (
        outcome.status == "rejected"
        and outcome.error_code == "invalid_record"
        and (outcome.error_field or "").split(".", 1)[0] == "models"
    )


def activity_known_unsupported(state: State) -> bool:
    """Whether the last push found that the server takes no work activity."""
    raw = state.meta(ACTIVITY_SUPPORTED_META)
    try:
        return raw is not None and json.loads(raw).get("supported") is False
    except (ValueError, AttributeError):
        return False


@dataclass(slots=True)
class ActivityDelivery:
    """What happened to the work activity records of a push."""

    records: int = 0
    #: Whether the server takes work activity; ``None`` when it was not asked (nothing to send).
    supported: bool | None = None
    sent: int = 0
    skipped_unchanged: int = 0
    skipped_final: int = 0
    #: Records held back because their usage record is not in the ledger as sent (yet).
    waiting: int = 0
    statuses: Counter[str] = field(default_factory=Counter)
    errors: Counter[str] = field(default_factory=Counter)
    warnings: Counter[str] = field(default_factory=Counter)
    #: Why the activity could not be sent at all (the usage push is not affected).
    error: str | None = None
    #: Records sent again without ``models`` after the server refused them for it.
    models_dropped: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "records": self.records,
            "supported": self.supported,
            "sent": self.sent,
            "skipped_unchanged": self.skipped_unchanged,
            "skipped_final": self.skipped_final,
            "waiting": self.waiting,
            "statuses": dict(self.statuses),
            "errors": dict(self.errors),
            "warnings": dict(self.warnings),
            "error": self.error,
            "models_dropped": self.models_dropped,
        }


def anchor_sent(ledger: State) -> Callable[[str], bool]:
    """Whether the usage record with this key is stored on the server (sent, kept after a conflict, or accepted
    before and only waiting to be updated)."""

    def check(key: str) -> bool:
        row = ledger.bucket(key)
        return row is not None and (row.status in (SENT, CONFLICT) or row.entry_id is not None)

    return check


def select_activity(
    wires: Sequence[dict[str, Any]],
    ledger: State,
    summary: ActivityDelivery,
    *,
    anchored: Callable[[str], bool],
    retry_rejected: bool = False,
) -> list[dict[str, Any]]:
    """The activity records a push sends: new or changed ones whose usage record is *anchored*.

    ``show-payload`` and ``push --dry-run`` call this on a scratch copy of the state.
    """
    out: list[dict[str, Any]] = []
    for wire in wires:
        row = ledger.activity(wire["idempotency_key"])
        if row is not None and row.status == SENT and row.payload_hash == payload_hash(wire):
            summary.skipped_unchanged += 1
            continue
        if row is not None and row.status == REJECTED and not retry_rejected and row.payload_hash == payload_hash(wire):
            summary.skipped_final += 1
            continue
        if not anchored(wire["usage_key"]):
            summary.waiting += 1
            continue
        out.append(wire)
    return out


def within_levels(record: ActivityRecord, taken: Sequence[str] | None) -> ActivityRecord:
    """*record* at the highest level up to its own that the server takes (*taken*; ``None``: any)."""
    if not taken or record.level in taken:
        return record
    for level in reversed(LEVELS[1 : LEVELS.index(record.level)]):
        if level in taken:
            return dataclasses.replace(record, level=level)
    return dataclasses.replace(record, level=COUNTS)


def deliver_activity(
    records: Sequence[ActivityRecord], sink: Sink, state: State | None, *, retry_rejected: bool = False
) -> ActivityDelivery:
    """Send the work activity records after the usage push (see the module docs); never fails the push."""
    summary = ActivityDelivery(records=len(records))
    send = getattr(sink, "send_activity", None)
    if not records or not callable(send):
        return summary
    ledger = state if (state is not None and sink.records_state) else None
    try:
        supported = getattr(sink, "activity_supported", None)
        summary.supported = bool(supported()) if callable(supported) else True
        if ledger is not None:
            memo = {"url": getattr(sink, "url", None), "supported": summary.supported}
            ledger.set_meta(ACTIVITY_SUPPORTED_META, json.dumps(memo))
            ledger.commit()
        if not summary.supported:
            return summary
        info = getattr(sink, "activity_info", None)
        answer = info() if callable(info) else None
        taken = getattr(answer, "levels", None)
        listed = getattr(answer, "optional_fields", None)
        accepted = frozenset(listed) if listed is not None else frozenset(ACTIVITY_OPTIONAL_FIELDS)
        if ledger is not None and taken is not None:
            memo = {
                "url": getattr(sink, "url", None),
                "supported": True,
                "levels": list(taken),
                # So that show-payload and push --dry-run, which stay offline, gate the same way.
                "optional_fields": sorted(accepted),
            }
            ledger.set_meta(ACTIVITY_SUPPORTED_META, json.dumps(memo))
            ledger.commit()
        # Before hashing: a record sent without them goes again once the server lists them.
        wires = [gate_activity_fields(within_levels(r, taken).to_wire(), accepted) for r in records]
        if ledger is None:
            to_send = wires
        else:
            to_send = select_activity(
                wires, ledger, summary, anchored=anchor_sent(ledger), retry_rejected=retry_rejected
            )
        summary.sent = len(to_send)
        outcomes: list[Outcome] = send(to_send) if to_send else []
    except SinkError as exc:
        summary.error = str(exc)
        return summary
    except Exception as exc:  # work activity must never break the usage push
        summary.error = f"unexpected {type(exc).__name__}"
        return summary
    by_key = {w["idempotency_key"]: w for w in to_send}
    #: The hash of each record as built, when what is stored is a copy sent without its models.
    built: dict[str, str] = {}
    retry = [by_key[o.idempotency_key] for o in outcomes if o.idempotency_key in by_key and refuses_models(o)]
    retry = [w for w in retry if "models" in w]
    if retry:
        # The models broke the server's totals rule (its usage records differ from ours): the rest of the
        # record still goes, and the same record is not tried with them again until it changes.
        stripped = {w["idempotency_key"]: {k: v for k, v in w.items() if k != "models"} for w in retry}
        try:
            again = send(list(stripped.values()))
        except SinkError as exc:
            summary.error = str(exc)
            again = []
        except Exception as exc:  # work activity must never break the usage push
            summary.error = f"unexpected {type(exc).__name__}"
            again = []
        summary.sent += len(stripped)
        retried = {o.idempotency_key: o for o in again if o.idempotency_key in stripped}
        for key in stripped:
            if key in retried:
                # Stored under the hash of the record as built, so it is not tried with its models again.
                built[key] = payload_hash(by_key[key])
                by_key[key] = stripped[key]
        # A resend that got no answer leaves the record as built, waiting: the next push tries it again.
        outcomes = [
            retried.get(o.idempotency_key)
            or (Outcome(o.idempotency_key, PENDING, "internal_error") if o.idempotency_key in stripped else o)
            for o in outcomes
        ]
        summary.models_dropped = sum(1 for o in retried.values() if o.accepted)
        if summary.models_dropped:
            summary.warnings["models_dropped"] += summary.models_dropped
    for outcome in outcomes:
        summary.statuses[outcome.status] += 1
        for code in outcome.warnings:
            summary.warnings[code] += 1
        settled = not outcome.accepted and outcome.error_code in ACTIVITY_SETTLED_ERRORS
        if settled and outcome.error_code:
            summary.warnings[outcome.error_code] += 1
        elif outcome.error_code and not outcome.accepted:
            summary.errors[outcome.error_code] += 1
        wire = by_key.get(outcome.idempotency_key)
        if ledger is None or wire is None:
            continue
        digest = built.get(outcome.idempotency_key) or payload_hash(wire)
        if outcome.accepted or settled:
            ledger.save_activity(wire, digest, SENT)
        elif outcome.status == PENDING or outcome.error_code in ACTIVITY_RETRY_ERRORS:
            ledger.save_activity(wire, digest, STATE_PENDING, error_code=outcome.error_code)
        else:
            ledger.save_activity(
                wire, digest, REJECTED, error_code=outcome.error_code, error_message=outcome.error_message
            )
    if ledger is not None:
        ledger.commit()
    return summary
