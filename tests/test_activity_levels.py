"""Work activity levels ``names`` and ``commits``: the allow-lists, the per-repository levels and the canaries."""

from __future__ import annotations

import contextlib
import io
import json
import os
import zlib
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from ai_usage_reporter.activity_names import (
    KNOWN_COMMANDS,
    OTHER,
    PathResolver,
    agent_type_name,
    allowed_commands,
    clean_branch,
    clean_subject,
    is_secret_name,
    looks_secret,
    mcp_server_name,
    safe_relative_path,
)
from ai_usage_reporter.activity_record import ActivityRecord, ActivityRecordError, CommitDetail
from ai_usage_reporter.adapters import DiscoveryContext, Registry
from ai_usage_reporter.adapters.claude_code import ClaudeCodeAdapter
from ai_usage_reporter.adapters.codex import CodexAdapter
from ai_usage_reporter.config import Config, ConfigError, parse_config
from ai_usage_reporter.enrich import GitInfo
from ai_usage_reporter.model import TokenCounts, UsageEvent
from ai_usage_reporter.pipeline import (
    Collected,
    _Part,
    build_activity,
    collect,
    deliver,
    deliver_activity,
    within_levels,
)
from ai_usage_reporter.sinks.json_sink import JsonSink
from ai_usage_reporter.sinks.specivo import SpecivoSink
from ai_usage_reporter.state import State
from ai_usage_reporter.testing import _Fake, validate_activity_records
from ai_usage_reporter.work_activity import (
    MAX_COMMANDS,
    GroupWork,
    ToolRun,
    argv_command_names,
    classify_command,
    command_names,
    summarise_names,
)
from tests.fixtures import activity_levels_home as fx
from tests.fixtures.work_activity_home import _edit

ALLOWED = allowed_commands()
NOW = datetime(2026, 11, 7, tzinfo=UTC)


# -- command names -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "names"),
    [
        ("FOO=secret ./scripts/deploy-prod.sh --token abc", ("other",)),
        ("python manage.py migrate", ("python",)),
        ('git -C /abs/path commit -m "msg"', ("git commit",)),
        ("git --no-pager -c core.x=y log --oneline", ("git log",)),
        ("git frobnicate --hard", ("git",)),
        ("git", ("git",)),
        ("cd x && FOO=1 uv run pytest -k y | tee log", ("cd", "pytest", "tee")),
        ("sudo -u root rm -rf /var/x", ("rm",)),
        ("PYTEST -q", ("pytest",)),
        ("python -m pytest tests/", ("pytest",)),
        ("python -m mysecretmodule.run", ("other",)),
        ("npx vitest run", ("vitest",)),
        ("timeout 30 make test", ("make",)),
        ('zsh -lc "npm test && git status"', ("npm", "git status")),
        ("alias ll='ls -l'; ll", ("alias", "other")),
        ("~/bin/tool --x", ("other",)),
        ("A=1 B=2", ()),
    ],
)
def test_command_names_never_carry_arguments(command: str, names: tuple[str, ...]) -> None:
    assert command_names(command, ALLOWED) == names
    # Classification is unchanged by the refactoring that shares the program finding.
    assert classify_command(command) in ("test", "git", "shell")


def test_command_names_of_an_argv_and_extra_commands() -> None:
    assert argv_command_names(["/bin/zsh", "-lc", "cd x && CI=1 npm test -- a"], ALLOWED) == ("cd", "npm")
    assert command_names("mytool --flag value", ALLOWED) == ("other",)
    assert command_names("mytool --flag value", allowed_commands(["mytool"])) == ("mytool",)
    # An extra name that is not a program name is ignored.
    assert "My/Tool" not in allowed_commands(["My/Tool"])
    assert all(name == name.lower() and "/" not in name and " " not in name for name in KNOWN_COMMANDS)


def test_classification_is_unchanged() -> None:
    assert classify_command("cd x && uv run pytest | tee log") == "test"
    assert classify_command("git -C x status") == "git"
    assert classify_command('zsh -lc "make test-unit"') == "test"
    assert classify_command("ls -la") == "shell"
    assert classify_command("FOO=1") == "shell"


# -- other names -------------------------------------------------------------------------------------


def test_mcp_server_and_agent_type_names() -> None:
    assert mcp_server_name("Specivo") == "specivo"
    assert mcp_server_name("plugin_context7_context7") == "plugin_context7_context7"
    assert mcp_server_name("bad/name") == OTHER
    assert mcp_server_name("x" * 65) == OTHER
    assert mcp_server_name(None) == OTHER
    assert agent_type_name("Python-Dev:Fastapi-Pro") == "python-dev:fastapi-pro"
    assert agent_type_name("Explore") == "explore"
    assert agent_type_name("a/b") == OTHER
    assert agent_type_name("has space") == OTHER
    assert agent_type_name("") is None and agent_type_name(3) is None


# -- paths -------------------------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return fx.make_repo(tmp_path)


def _resolver(repo: Path) -> PathResolver:
    git = fx.FakeGit(repo)
    return PathResolver(GitInfo(runner=git).toplevel)


def test_paths_inside_the_repository_are_relative(repo: Path) -> None:
    paths = _resolver(repo)
    cwd = str(repo)
    assert paths.relative(cwd, str(repo / "src" / "a.py")) == "src/a.py"
    assert paths.relative(cwd, "src/b.py") == "src/b.py"
    assert paths.relative(str(repo / "src"), "../docs/c.md") == "docs/c.md"
    # A symlinked working directory still gives repository-relative paths.
    link = str(repo.parent / "app-link")
    assert paths.relative(link, f"{link}/src/d.py") == "src/d.py"
    assert paths.relative(link, "src/e.py") == "src/e.py"


@pytest.mark.parametrize(
    "path",
    [
        "/etc/hosts",
        "~/notes.md",
        "../sibling/file",
        ".env.local",
        ".env",
        "config/prod.env",
        "src/server.pem",
        "keys/deploy.key",
        "id_rsa",
        "config/credentials.json",
        "secrets/a.txt",
        "src/a\x1b.py",
        "src/a\u202e.py",
        "src/a:b.py",
        "src\\a.py",
        "x" * 256,
        "",
    ],
)
def test_paths_that_are_never_named(repo: Path, path: str) -> None:
    if "\\" in path and os.sep == "\\":
        pytest.skip("on Windows a backslash separates directories: src\\a.py is the file src/a.py")
    assert _resolver(repo).relative(str(repo), path) is None


def test_paths_outside_through_a_symlink_or_without_a_repository(repo: Path, tmp_path: Path) -> None:
    paths = _resolver(repo)
    os.symlink(repo.parent / "sibling", repo / "src" / "escape")
    assert paths.relative(str(repo), str(repo / "src" / "escape" / "f.txt")) is None
    assert paths.relative(str(repo.parent / "sibling"), str(repo.parent / "sibling" / "f.txt")) is None  # no repo
    assert paths.relative(None, "src/a.py") is None
    assert paths.relative("relative/cwd", "src/a.py") is None
    assert paths.relative(str(repo), str(repo)) is None


def test_safe_relative_path_and_secret_names() -> None:
    assert safe_relative_path("src/app/main.py") == "src/app/main.py"
    for bad in ("/a", "~/a", "a/../b", "./a", "a//b", "C:/a", "a\x85b", 5):
        assert safe_relative_path(bad) is None
    assert is_secret_name("deploy/.ENV.production") and is_secret_name("a/Credentials.yml")
    assert not is_secret_name("src/environment.py") and not is_secret_name("docs/keys.md")


# -- commit subjects and branches --------------------------------------------------------------------


def test_commit_subjects_and_branches_are_cleaned() -> None:
    assert clean_subject("fix:\x1b[31m colour\x07 and \u202etext") == "fix: [31m colour and text"
    assert clean_subject("x" * 300) == "x" * 200
    assert clean_subject("") is None and clean_subject("   ") is None and clean_subject(None) is None
    assert clean_subject("rotate token=ghp_abcdefghijklmnopqrstuvwxyz0123456789") is None
    assert clean_subject("add key AKIAABCDEFGHIJKLMNOP") is None
    assert clean_subject("use https://user:hunter2@example.com/x") is None
    assert clean_subject(f"revert {'a1' * 20}") is not None  # a hex SHA is no secret
    assert clean_branch("refs/heads/feat/x") == "feat/x"
    assert clean_branch("refs/tags/v1") is None and clean_branch("refs/remotes/origin/x") is None
    assert clean_branch("refs/heads/sk-abcdefghijklmnopqrstuvwxyz") is None
    assert looks_secret("Q2hhbmdlTWVQbGVhc2VJQW1BUmFuZG9tS2V5MTIz") and not looks_secret("plain words here")


# -- the record ---------------------------------------------------------------------------------------

NAMES_VALUES: dict[str, Any] = {
    "mcp_servers": (("specivo", 2, 3),),
    "commands": (("pytest", 2, 1),),
    "files": (("src/a.py", 1, 2, 0),),
    "files_outside": 1,
    "agent_type": "explore",
    "commits": (CommitDetail(sha=fx.SHA_1, branch="main", committed_at="2026-11-05T10:00:00Z", subject="s"),),
}


def _record(level: str, **values: Any) -> ActivityRecord:
    return ActivityRecord("k", "u", "claude-code", "s-1", date(2026, 11, 5), level=level, **values)


@pytest.mark.parametrize("name", sorted(NAMES_VALUES))
def test_a_counts_record_never_holds_a_names_or_commits_field(name: str) -> None:
    wire = _record("counts", **{name: NAMES_VALUES[name]}).to_wire(now=NOW)
    assert name not in wire
    assert wire == _record("counts").to_wire(now=NOW)


def test_a_names_record_holds_no_commits() -> None:
    wire = _record("names", **NAMES_VALUES).to_wire(now=NOW)
    assert "commits" not in wire
    assert wire["commands"] == [{"name": "pytest", "count": 2, "failed": 1}]
    assert wire["files"] == [{"path": "src/a.py", "edits": 1, "added": 2, "removed": 0}]
    assert wire["agent_type"] == "explore" and wire["files_outside"] == 1
    validate_activity_records([wire])
    commits = _record("commits", **NAMES_VALUES).to_wire(now=NOW)
    assert commits["commits"] == [
        {"sha": fx.SHA_1, "branch": "main", "subject": "s", "committed_at": "2026-11-05T10:00:00Z"}
    ]
    validate_activity_records([commits])


def test_the_serializer_checks_the_names_again() -> None:
    record = _record(
        "commits",
        mcp_servers=(("bad/name", 1, 1), ("ok", 1, 1)),
        commands=(("./deploy.sh", 1, 0), ("git push --force", 1, 0), ("git commit", 1, 0), ("other", 1, 1)),
        files=(("/etc/hosts", 1, 1, 0), ("src/.env.local", 1, 0, 0), ("src/ok.py", 1, 1, 1)),
        files_outside=2,
        agent_type="a/b",
        commits=(
            CommitDetail(sha="xyz"),
            CommitDetail(sha=fx.SHA_2.upper(), branch="feat/\x1bx", subject="rotate token=abcdefgh1234"),
            CommitDetail(sha=fx.SHA_2, subject="again"),
        ),
    )
    wire = record.to_wire(now=NOW)
    assert wire["mcp_servers"] == [
        {"server": "ok", "count": 1, "seconds": 1},
        {"server": "other", "count": 1, "seconds": 1},
    ]
    assert wire["commands"] == [
        {"name": "other", "count": 3, "failed": 1},
        {"name": "git commit", "count": 1, "failed": 0},
    ]
    assert wire["files"] == [{"path": "src/ok.py", "edits": 1, "added": 1, "removed": 1}]
    assert wire["files_outside"] == 4
    assert wire["agent_type"] == "other"
    assert wire["commits"] == [{"sha": fx.SHA_2}]
    validate_activity_records([wire])
    with pytest.raises(ActivityRecordError):
        _record("names", commands=(("pytest", 1, 2),)).to_wire(now=NOW)


def test_lists_are_kept_within_the_contracts_limits() -> None:
    runs = [
        ToolRun(start=float(i), stop=float(i) + 1, category="shell", commands=(f"cmd{i}",), seconds=1.0)
        for i in range(150)
    ]
    runs += [
        ToolRun(start=0.0, stop=1.0, category="edit", files=(f"h{i}",), named_files=((f"h{i}", f"f{i}.py", 1, 0),))
        for i in range(250)
    ]
    summary = summarise_names(GroupWork(runs=runs))
    assert len(summary.commands) == MAX_COMMANDS and summary.commands[0] == ("other", 51, 0)
    assert len(summary.files) == 200 and summary.files_outside == 50
    wire = _record("names", commands=summary.commands, files=summary.files, files_outside=50).to_wire(now=NOW)
    validate_activity_records([wire])


def test_a_server_that_takes_fewer_levels_gets_the_record_lower() -> None:
    record = _record("commits", **NAMES_VALUES)
    assert within_levels(record, ["counts", "names"]).level == "names"
    assert within_levels(record, ["counts"]).to_wire(now=NOW) == _record("counts").to_wire(now=NOW)
    assert within_levels(record, None) is record


# -- config --------------------------------------------------------------------------------------------


def test_extra_commands_config() -> None:
    config = parse_config({"activity": {"level": "names", "extra_commands": ["mytool", "my-tool2"]}})
    assert config.activity_extra_commands == ("mytool", "my-tool2")
    for bad in (["./x.sh"], ["My Tool"], "mytool", [3]):
        with pytest.raises(ConfigError):
            parse_config({"activity": {"extra_commands": bad}})


# -- collecting at each level ----------------------------------------------------------------------------


def _collect(home: Path, adapter: Any, config: Config, git: fx.FakeGit | None, state: State | None = None) -> Collected:
    return collect(
        config,
        Registry(adapters={adapter.name: adapter}),
        state=state,
        context_for=lambda a, roots: DiscoveryContext(home=home, env={}, roots=roots),
        git=GitInfo(runner=git) if git is not None else None,
        now=NOW,
    )


@pytest.fixture
def claude_home(tmp_path: Path, repo: Path) -> Path:
    return fx.build_claude(tmp_path / "home", repo)


def _level(level: str, **repos: str) -> Config:
    return parse_config({"activity": {"level": level, "repos": repos}})


def _by_kind(collected: Collected) -> dict[str, dict[str, Any]]:
    out = {}
    for record in collected.activity:
        wire = record.to_wire(now=NOW)
        out[wire["thread_kind"]] = wire
    return out


def test_claude_code_at_names(claude_home: Path, repo: Path) -> None:
    collected = _collect(claude_home, ClaudeCodeAdapter(), _level("names"), fx.FakeGit(repo))
    wires = _by_kind(collected)
    main, sub = wires["main"], wires["subagent"]
    validate_activity_records(list(wires.values()))
    assert main["level"] == "names" and "commits" not in main
    assert {c["name"]: (c["count"], c["failed"]) for c in main["commands"]} == {
        "cd": (1, 1),
        "pytest": (1, 1),
        "tee": (1, 1),
        "python": (1, 0),
        "git commit": (1, 0),
        "other": (1, 0),
        "git status": (1, 0),
        "curl": (1, 0),
    }
    assert main["files"] == [
        {"path": f"src/{fx.PATH_CANARY}.py", "edits": 2, "added": 3, "removed": 1},
        {"path": "docs/guide.md", "edits": 1, "added": 4, "removed": 0},
    ]
    assert main["files_outside"] == 5 and main["files_changed"] == 7
    assert main["mcp_servers"] == [
        {"server": "notes", "count": 1, "seconds": 3},
        {"server": "other", "count": 1, "seconds": 1},
    ]
    assert "agent_type" not in main
    assert sub["agent_type"] == "python-dev:fastapi-pro"
    assert sub["commands"] == [{"name": "ls", "count": 1, "failed": 0}]
    assert sub["files"] == [{"path": "src/linked.py", "edits": 1, "added": 1, "removed": 0}]


def test_claude_code_at_commits(claude_home: Path, repo: Path) -> None:
    collected = _collect(claude_home, ClaudeCodeAdapter(), _level("commits"), fx.FakeGit(repo))
    wires = _by_kind(collected)
    validate_activity_records(list(wires.values()))
    assert "commits" not in wires["subagent"]
    assert wires["main"]["commits"] == [
        {"sha": fx.SHA_1, "branch": f"feat/{fx.BRANCH_CANARY}", "subject": f"feat: add {fx.SUBJECT_CANARY}",
         "committed_at": "2026-11-05T10:00:30Z"},
        {"sha": fx.SHA_2, "subject": "fix: [31m colour and text", "committed_at": "2026-11-05T10:00:40Z"},
        {"sha": fx.SHA_3, "branch": "main", "subject": "x" * 200, "committed_at": "2026-11-05T10:01:00Z"},
        {"sha": fx.SHA_4, "branch": "main", "committed_at": "2026-11-05T10:01:10Z"},
        {"sha": fx.SHA_5, "branch": "main", "committed_at": "2026-11-05T10:01:20Z"},
        {"sha": fx.SHA_6, "branch": "main", "subject": "Fix login", "committed_at": "2026-11-05T10:01:40Z"},
    ]  # fmt: skip


def test_a_repository_held_at_counts_under_a_global_commits(claude_home: Path, repo: Path) -> None:
    git = fx.FakeGit(repo)
    collected = _collect(claude_home, ClaudeCodeAdapter(), _level("commits", **{"github.com/acme/*": "counts"}), git)
    plain = _collect(claude_home, ClaudeCodeAdapter(), Config(), fx.FakeGit(repo))
    wires = [r.to_wire(now=NOW) for r in collected.activity]
    assert wires and all(w["level"] == "counts" for w in wires)
    # Byte for byte what a counts reporter sends, and no git log of commit subjects was run.
    assert wires == [r.to_wire(now=NOW) for r in plain.activity]
    assert not any("--source" in call for call in git.calls)


def test_an_unknown_repository_never_exceeds_counts(claude_home: Path, repo: Path) -> None:
    collected = _collect(claude_home, ClaudeCodeAdapter(), _level("commits"), fx.FakeGit(repo, remote=None))
    assert collected.activity and {r.level for r in collected.activity} == {"counts"}
    assert all(r.commands is None and r.files is None for r in collected.activity)
    no_git = _collect(claude_home, ClaudeCodeAdapter(), _level("commits"), None)
    assert {r.level for r in no_git.activity} == {"counts"}


def test_codex_at_names(tmp_path: Path, repo: Path) -> None:
    home = fx.build_codex(tmp_path / "home", repo)
    collected = _collect(home, CodexAdapter(), _level("names"), fx.FakeGit(repo))
    (wire,) = [r.to_wire(now=NOW) for r in collected.activity]
    validate_activity_records([wire])
    assert wire["commands"] == [{"name": "cd", "count": 1, "failed": 1}, {"name": "npm", "count": 1, "failed": 1}]
    assert wire["mcp_servers"] == [{"server": "specivo", "count": 1, "seconds": 4}]
    assert wire["files"] == [{"path": f"src/{fx.PATH_CANARY}-codex.py", "edits": 1, "added": 1, "removed": 1}]
    assert wire["files_outside"] == 1


def test_a_group_spanning_repositories_takes_the_lowest_level() -> None:
    config = _level("names", **{"github.com/client/*": "counts"})
    when = datetime(2026, 11, 5, 10, tzinfo=UTC)
    event = UsageEvent(tool="codex", session_id="s-1", model="m", timestamp=when, tokens=TokenCounts(input=1))
    run = ToolRun(start=when.timestamp(), stop=when.timestamp() + 5, category="test", commands=("pytest",), seconds=5)
    group = ("codex", "s-1", date(2026, 11, 5), None)
    anchor = _anchor()

    def build(repos: set[str | None]) -> ActivityRecord:
        (record,) = build_activity(
            config, [_Part(0, None, run=run)], [event], None, {group: anchor}, {}, NOW, {group: repos}
        )
        return record

    assert build({fx.REPO}).level == "names" and build({fx.REPO}).commands == (("pytest", 1, 0),)
    mixed = build({fx.REPO, "github.com/client/x"})
    assert mixed.level == "counts" and "commands" not in mixed.to_wire(now=NOW)
    assert build({fx.REPO, None}).level == "counts"


def _anchor() -> Any:
    class Anchor:
        idempotency_key = "usage-key"
        session_id = "s-1"

        def to_wire(self) -> dict[str, Any]:
            return {"attribution": {"repo": fx.REPO}}

    return Anchor()


def test_changing_the_level_reparses_and_drops_kept_names(claude_home: Path, repo: Path) -> None:
    with State.in_memory() as state:
        _collect(claude_home, ClaudeCodeAdapter(), Config(), fx.FakeGit(repo), state)
        assert fx.PATH_CANARY not in _state_text(state)
        named = _collect(claude_home, ClaudeCodeAdapter(), _level("names"), fx.FakeGit(repo), state)
        assert named.reports["claude-code"].parsed == 2  # parsed again for the new level
        assert any(r.files for r in named.activity)
        assert fx.PATH_CANARY in _state_text(state)  # the parse cache keeps the allowed names
        # A run that reads no file of the adapter (another source selected) still drops the old parses.
        state.forget_other_name_detail("claude-code", "claude-code/5")
        assert fx.PATH_CANARY not in _state_text(state)
        _collect(claude_home, ClaudeCodeAdapter(), _level("names"), fx.FakeGit(repo), state)
        again = _collect(claude_home, ClaudeCodeAdapter(), Config(), fx.FakeGit(repo), state)
        assert again.reports["claude-code"].parsed == 2
        assert fx.PATH_CANARY not in _state_text(state)


# -- canaries at every level -----------------------------------------------------------------------------


def _state_text(state: State) -> str:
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


@pytest.mark.parametrize("level", ["off", "counts", "names", "commits"])
def test_canaries_at_every_level(tmp_path: Path, repo: Path, level: str) -> None:
    home = fx.build_codex(fx.build_claude(tmp_path / "home", repo), repo)
    raw = "".join(p.read_text("utf-8", errors="replace") for p in home.rglob("*") if p.is_file())
    raw += fx.commit_log_lines()  # what git answers (a commit body)
    for canary in (*fx.NEVER, fx.PATH_CANARY):
        assert canary in raw, f"canary {canary!r} is not planted"
    config = _level(level)
    registry = Registry(adapters={"claude-code": ClaudeCodeAdapter(), "codex": CodexAdapter()})
    console = io.StringIO()
    json_out = io.StringIO()
    fake = _Fake()
    with State.in_memory() as state, contextlib.redirect_stdout(console), contextlib.redirect_stderr(console):
        collected = collect(
            config,
            registry,
            state=state,
            context_for=lambda a, roots: DiscoveryContext(home=home, env={}, roots=roots),
            git=GitInfo(runner=fx.FakeGit(repo)),
        )
        JsonSink(stream=json_out).send([r.to_wire() for r in collected.records])
        JsonSink(stream=json_out).send_activity([r.to_wire() for r in collected.activity])
        sink = SpecivoSink("https://specivo.invalid", "spv_test", transport=fake, sleep=lambda s: None)
        deliver(collected.records, sink, state)
        deliver_activity(collected.activity, sink, state)
        stored = _state_text(state)
        reprs = "".join(repr(r) for r in [*collected.records, *collected.activity])
    bodies = b"".join([*fake.bodies, *fake.activity_bodies]).decode("utf-8", errors="replace")
    outputs = {
        "json sink": json_out.getvalue(),
        "http bodies": bodies,
        "console": console.getvalue(),
        "state": stored,
        "records": reprs,
    }
    for canary in fx.NEVER:
        for where, text in outputs.items():
            assert canary not in text, f"canary {canary!r} leaked into the {where} at {level}"
    sends_names = level in ("names", "commits")
    sends_commits = level == "commits"
    for where, text in outputs.items():
        assert (fx.PATH_CANARY in text) == (sends_names and where != "console"), (where, level)
        assert (fx.SUBJECT_CANARY in text) == (sends_commits and where != "console"), (where, level)
        assert (fx.BRANCH_CANARY in text) == (sends_commits and where != "console"), (where, level)
    if level == "off":
        assert not collected.activity and not fake.activity_bodies
    else:
        sent = [r for body in fake.activity_bodies for r in json.loads(body)["records"]]
        assert sent and {r["level"] for r in sent} == {level}
        validate_activity_records(sent)


def test_doctor_prints_each_patterns_level_and_warns_about_more_than_global(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from ai_usage_reporter.cli import _print_activity_settings

    config = parse_config(
        {
            "git_enrichment": False,
            "activity": {
                "level": "counts",
                "extra_commands": ["mytool"],
                "repos": {"github.com/acme/*": "commits", "github.com/client/*": "off"},
            },
        }
    )
    _print_activity_settings(config, Collected(records=[], reports={}), argparse.Namespace(no_git=False))
    out = capsys.readouterr().out
    assert "repositories github.com/acme/*: commits (warning: more than the global level counts)" in out
    assert "repositories github.com/client/*: off\n" in out
    assert "extra command names: mytool" in out
    assert "levels names and commits need git" in out


# -- other repositories inside or after an allowed one ----------------------------------------------------


def test_a_nested_repository_inside_an_allowed_one_is_never_named(repo: Path) -> None:
    nested = repo / "vendor" / "client-lib"
    (nested / "src").mkdir(parents=True)
    (nested / ".git").write_text("gitdir: ../../.git/modules/client-lib\n", encoding="utf-8")  # a submodule
    clone = repo / "third_party" / "other"
    (clone / ".git").mkdir(parents=True)  # a nested clone
    paths = _resolver(repo)
    assert paths.relative(str(repo), str(nested / "src" / "secret_plan.py")) is None
    assert paths.relative(str(repo), str(nested / "README.md")) is None
    assert paths.relative(str(repo), str(clone / "x.py")) is None
    assert paths.relative(str(repo), str(repo / "vendor" / "own.py")) == "vendor/own.py"


def test_an_excluded_directory_inside_an_allowed_repository_is_never_named(claude_home: Path, repo: Path) -> None:
    config = parse_config({"exclude_paths": [str(repo / "docs")], "activity": {"level": "names"}})
    wires = _by_kind(_collect(claude_home, ClaudeCodeAdapter(), config, fx.FakeGit(repo)))
    assert [f["path"] for f in wires["main"]["files"]] == [f"src/{fx.PATH_CANARY}.py"]
    assert wires["main"]["files_outside"] == 6
    resolver = PathResolver(GitInfo(runner=fx.FakeGit(repo)).toplevel, lambda path: path.startswith(str(repo / "src")))
    assert resolver.relative(str(repo), "src/a.py") is None and resolver.relative(str(repo), "docs/a.md") == "docs/a.md"


def _second_repo(repo: Path) -> Path:
    other = repo.parent / "client"
    (other / "src").mkdir(parents=True)
    return other


def test_a_codex_session_moving_into_an_off_repository_names_nothing_there(tmp_path: Path, repo: Path) -> None:
    other = _second_repo(repo)
    rollout = fx.codex_rollout(repo)
    # The session moves into the client's repository and edits a file there; the logged URL stays the first one.
    rollout.lines.append(
        {"timestamp": "2026-11-05T14:01:13.000Z", "type": "turn_context", "ordinal": len(rollout.lines),
         "payload": {"cwd": str(other), "model": rollout.model}}
    )  # fmt: skip
    rollout.prompt("14:02:00")
    changes = {str(other / "src" / f"{fx.CANARY_OUTSIDE}.py"): {"type": "update", "unified_diff": "@@\n+x\n"}}
    rollout.item("14:02:10", "14:02:11", "FileChange", changes=changes, status="completed")
    rollout.command("14:02:20", "14:02:21", command=["make", "deploy"], parsed_cmd=[{"type": "unknown"}])
    rollout.reasoning("14:02:21", "14:02:30").usage("14:02:31").end("14:02:32")
    home = tmp_path / "home"
    rollout.write(home)
    git = fx.FakeGit(repo, others={other: "https://github.com/client/app.git"})
    config = _level("names", **{"github.com/client/*": "off"})
    wires = [r.to_wire(now=NOW) for r in _collect(home, CodexAdapter(), config, git).activity]
    text = json.dumps(wires)
    assert fx.CANARY_OUTSIDE not in text and '"make"' not in text
    assert any(f["path"] == f"src/{fx.PATH_CANARY}-codex.py" for w in wires for f in w.get("files", []))


def test_a_claude_session_moving_into_an_off_repository_names_nothing_there(tmp_path: Path, repo: Path) -> None:
    other = _second_repo(repo)
    main = fx.RepoSession(fx.SESSION, str(repo))
    main.prompt("2026-11-05T10:00:00.000Z", origin="human")
    main.answer("2026-11-05T10:00:05.000Z", tool="Bash", call="a", arguments={"command": "pytest"})
    main.tool_result("2026-11-05T10:00:06.000Z", "a")
    main.cwd = str(other)
    path = str(other / "src" / f"{fx.CANARY_OUTSIDE}.py")
    main.answer("2026-11-05T10:00:10.000Z", tool="Edit", call="b", arguments={"file_path": path})
    main.tool_result("2026-11-05T10:00:11.000Z", "b", result=_edit(path, ["+x"]))
    main.answer("2026-11-05T10:00:15.000Z", tool="Bash", call="c", arguments={"command": "make deploy"})
    main.tool_result("2026-11-05T10:00:16.000Z", "c")
    main.answer("2026-11-05T10:00:20.000Z")
    home = tmp_path / "home"
    main.write(home)
    git = fx.FakeGit(repo, others={other: "https://github.com/client/app.git"})
    config = _level("names", **{"github.com/client/*": "off"})
    wires = [r.to_wire(now=NOW) for r in _collect(home, ClaudeCodeAdapter(), config, git).activity]
    text = json.dumps(wires)
    assert fx.CANARY_OUTSIDE not in text and '"make"' not in text


def test_review_findings_on_secrets_and_names() -> None:
    for text in (
        "password is hunter2",
        "use pass: hunter2",
        "DB_PASS=hunter2x",
        "Authorization: Bearer abcdefgh12345",
        "add api key d41d8cd98f00b204e9800998ecf8427e",
    ):
        assert clean_subject(text) is None, text
    assert clean_subject(f"revert {'ab' * 20}") is not None
    for path in ("token.json", "keys/service-account-prod.json", "AuthKey.p8", "kubeconfig", ".ssh/authorized_keys",
                 ".git/config", "a\u200bb.py", "a\u2028b.py"):  # fmt: skip
        assert safe_relative_path(path) is None, path
    # The serializer sends only allowed command names, whatever the record object holds.
    wire = _record("names", commands=(("acme-client-deploy", 1, 0), ("pytest", 1, 0))).to_wire(now=NOW)
    assert {c["name"] for c in wire["commands"]} == {"other", "pytest"}
    extra = replace(
        _record("names", commands=(("mytool", 1, 0),)), allowed_commands=allowed_commands(["mytool"])
    ).to_wire(now=NOW)
    assert extra["commands"] == [{"name": "mytool", "count": 1, "failed": 0}]
    assert _record("names", agent_type=5).to_wire(now=NOW)["agent_type"] == "other"


def test_the_preview_lowers_records_like_a_push() -> None:
    from ai_usage_reporter.pipeline import ACTIVITY_SUPPORTED_META, activity_known_levels

    with State.in_memory() as state:
        assert activity_known_levels(state) is None
        state.set_meta(ACTIVITY_SUPPORTED_META, json.dumps({"supported": True, "levels": ["counts"]}))
        assert activity_known_levels(state) == ["counts"]
        record = _record("commits", **NAMES_VALUES)
        assert within_levels(record, activity_known_levels(state)).to_wire(now=NOW) == _record("counts").to_wire(
            now=NOW
        )
