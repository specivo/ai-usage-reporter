"""The allow-lists of the ``names`` and ``commits`` work activity levels.

This module decides which names may ever leave the machine. Everything here
is an **allow-list**: a value is sent only when it passes, and anything else
becomes ``other`` (a command, an MCP server, a subagent type), is counted but
not named (a file, in ``files_outside``) or is left out (a commit's subject or
branch).

- **Command names** (:func:`command_name`): the program's lower-cased base
  name, only when it is on :data:`KNOWN_COMMANDS` or the person's
  ``[activity] extra_commands``; for ``git`` the verb is appended when it is on
  :data:`GIT_VERBS` (``git commit``). Never an argument, an option value, an
  environment assignment, a script path or an alias.
- **MCP servers** (:func:`mcp_server_name`): lower-cased, matching
  :data:`SLUG`. **Subagent types** (:func:`agent_type_name`): lower-cased,
  matching :data:`AGENT_TYPE` (a slug that may also hold ``:``, the plugin
  separator of ``plugin:agent``).
- **Paths** (:class:`PathResolver`): an edited file is named only by its path
  relative to the git top level of the session's working directory (both with
  symbolic links resolved), only when it lies inside, has no ``..`` segment,
  no ``:``, backslash, control or bidirectional formatting character, is at
  most 255 characters, and no segment matches :data:`SECRET_NAME_PATTERNS`.
- **Commit subjects and branches** (:func:`clean_subject`,
  :func:`clean_branch`): control and bidirectional formatting characters are
  removed, the subject is cut to 200 characters, and a value that looks like it
  holds a credential (:func:`looks_secret`) is left out.

Pure apart from :class:`PathResolver`, which resolves symbolic links on the
local file system (it reads no file).
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass

#: What a name that is not allowed is sent as.
OTHER = "other"

#: Programs whose base name may be sent at level ``names`` (``[activity] extra_commands`` adds more).
KNOWN_COMMANDS: frozenset[str] = frozenset(
    {
        # version control
        "git", "gh", "glab", "hg", "svn", "git-lfs", "pre-commit",
        # python
        "python", "python3", "pip", "pip3", "pipx", "uv", "uvx", "poetry", "pdm", "hatch", "rye", "pipenv",
        "conda", "mamba", "pixi", "pytest", "py.test", "tox", "nox", "ruff", "mypy", "pyright", "black",
        "isort", "flake8", "pylint", "bandit", "coverage", "alembic", "celery", "uvicorn", "gunicorn",
        "django-admin", "ipython", "jupyter", "mkdocs", "sphinx-build", "twine", "maturin",
        # javascript
        "node", "npm", "pnpm", "yarn", "bun", "deno", "tsc", "tsx", "eslint", "prettier", "biome", "jest",
        "vitest", "mocha", "playwright", "vite", "webpack", "esbuild", "rollup", "next", "nx", "turbo", "ng",
        "corepack", "nvm", "volta",
        # other languages
        "go", "gofmt", "golangci-lint", "cargo", "rustc", "rustup", "rustfmt", "clippy-driver", "java",
        "javac", "mvn", "gradle", "gradlew", "kotlin", "kotlinc", "sbt", "dotnet", "ruby", "gem", "bundle",
        "rake", "rails", "rspec", "rubocop", "php", "composer", "phpunit", "swift", "swiftc", "xcodebuild",
        "xcrun", "clang", "clang++", "gcc", "g++", "cc", "c++", "ld", "cmake", "ctest", "ninja", "meson",
        "make", "gmake", "just", "task", "zig", "elixir", "mix", "erl", "ghc", "cabal", "stack", "lua",
        "perl", "r", "rscript", "julia", "dart", "flutter", "scala", "clojure", "lein",
        # containers, cloud, infrastructure
        "docker", "docker-compose", "podman", "kubectl", "helm", "k9s", "minikube", "kind", "terraform",
        "tofu", "ansible", "ansible-playbook", "vagrant", "aws", "gcloud", "az", "doctl", "flyctl", "vercel",
        "netlify", "wrangler", "heroku", "systemctl", "journalctl", "launchctl", "brew", "apt", "apt-get",
        "dnf", "yum", "pacman", "apk", "nix", "snap",
        # databases and services
        "psql", "pg_dump", "pg_restore", "mysql", "sqlite3", "redis-cli", "mongosh",
        # shell utilities
        "ls", "cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag", "fd", "find",
        "sed", "awk", "gawk", "cut", "sort", "uniq", "wc", "tr", "tee", "xargs", "diff", "cmp", "patch",
        "echo", "printf", "pwd", "cd", "pushd", "popd", "mkdir", "rmdir", "rm", "mv", "cp", "ln", "touch",
        "chmod", "chown", "stat", "file", "du", "df", "tree", "realpath", "dirname", "basename", "readlink",
        "which", "whereis", "type", "test", "true", "false", "sleep", "date", "env", "export", "source",
        "set", "unset", "alias", "kill", "ps", "top", "htop", "lsof", "uname", "whoami", "id", "hostname",
        "tar", "zip", "unzip", "gzip", "gunzip", "zcat", "xz", "bzip2", "jq", "yq", "base64", "shasum",
        "sha256sum", "md5", "md5sum", "openssl", "curl", "wget", "http", "ssh", "scp", "rsync", "sftp",
        "nc", "ping", "dig", "nslookup", "column", "nl", "paste", "join", "split", "comm", "fold", "rev",
        "seq", "yes", "watch", "tmux", "screen", "open", "xdg-open", "pbcopy", "pbpaste", "say", "man",
        "bash", "sh", "zsh", "fish", "code", "vim", "nvim", "nano", "emacs", "sqlfluff", "shellcheck",
        "shfmt", "hadolint", "actionlint", "codespell", "ffmpeg", "convert", "magick", "sips", "pandoc",
    }
)  # fmt: skip

#: ``git`` verbs that may follow ``git`` in a command name (``git commit``).
GIT_VERBS: frozenset[str] = frozenset(
    {
        "add", "am", "apply", "archive", "bisect", "blame", "branch", "bundle", "checkout", "cherry-pick",
        "clean", "clone", "commit", "config", "describe", "diff", "difftool", "fetch", "format-patch", "fsck",
        "gc", "grep", "init", "log", "ls-files", "ls-remote", "ls-tree", "merge", "merge-base", "mergetool",
        "mv", "notes", "pull", "push", "range-diff", "rebase", "reflog", "remote", "reset", "restore",
        "rev-list", "rev-parse", "revert", "rm", "shortlog", "show", "show-ref", "sparse-checkout", "stash",
        "status", "submodule", "switch", "tag", "worktree", "cat-file", "lfs", "maintenance",
    }
)  # fmt: skip

#: git options before the verb that take a separate value (``git -C <path> commit``).
GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"})

#: A command name as the contract accepts it (without the git verb).
COMMAND_NAME = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,31}$")
#: An MCP server name that may be sent (after lower-casing).
SLUG = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
#: A subagent type that may be sent (after lower-casing): a slug that may hold ``:`` (``plugin:agent``).
AGENT_TYPE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,63}$")

#: File names (any segment of a path, case-insensitive) that are never named, only counted.
SECRET_NAME_PATTERNS: tuple[str, ...] = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx",
    "*.ovpn", "id_*", "*credential*", "*secret*", "*password*", "*passwd*", ".netrc", ".npmrc",
    ".pypirc", ".pgpass", ".htpasswd", ".git-credentials", "*.tfstate", "*.tfstate.*", "*.tfvars",
    "token.json", "*token*.json", "service-account*", "*.p8", "*.ppk", "*.age", "*.gpg", "*.asc", "kubeconfig",
    ".kube", ".ssh", ".gnupg", ".aws", ".docker", ".git",
)  # fmt: skip
MAX_PATH = 255
MAX_SUBJECT = 200
MAX_BRANCH = 255
#: C0 and C1 control characters and bidirectional formatting characters (never sent).
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\u061c\ufeff]")

#: Values that look like they hold a credential: a commit subject or branch matching one is left out.
_SECRET_VALUE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|sk-[A-Za-z0-9_-]{20,}|sk_live_[A-Za-z0-9]{10,}|rk_live_[A-Za-z0-9]{10,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{30,}|spv_[A-Za-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|(?:password|passwd|pass|pwd|secret|token|api[_-]?key|access[_-]?key|auth|authorization)\w*\s*[:=]\s*\S{4,}"
    r"|(?:password|passwd|pwd)\s+(?:is\s+)?\S{4,}|bearer\s+\S{8,}"
    r"|[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@)",
    re.IGNORECASE,
)
#: A long run of letters and digits, mixed case and digits: a random key rather than a word or a hex SHA.
_RANDOM_RUN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")


# -- commands ----------------------------------------------------------------------------------------


def git_verb(arguments: Sequence[str]) -> str | None:
    """The verb of ``git <global options> <verb> ...`` when it is on :data:`GIT_VERBS`."""
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if word in GIT_VALUE_OPTIONS:
            index += 2
        elif word.startswith("-"):
            index += 1
        else:
            return word if word in GIT_VERBS else None
    return None


def command_name(program: str, arguments: Sequence[str], allowed: Collection[str]) -> str:
    """The name sent for one program: its base name when allowed (``git`` with its verb), else ``other``."""
    if program not in allowed or not COMMAND_NAME.match(program):
        return OTHER
    if program == "git":
        verb = git_verb(arguments)
        return f"git {verb}" if verb else "git"
    return program


def allowed_commands(extra: Collection[str] = ()) -> frozenset[str]:
    """:data:`KNOWN_COMMANDS` and the person's extra names (each must already match :data:`COMMAND_NAME`)."""
    return KNOWN_COMMANDS | frozenset(name for name in extra if COMMAND_NAME.match(name))


# -- other names -------------------------------------------------------------------------------------


def mcp_server_name(raw: object) -> str:
    """The MCP server name sent: lower-cased when it is a slug, else ``other``."""
    if not isinstance(raw, str):
        return OTHER
    name = raw.strip().lower()
    return name if SLUG.match(name) else OTHER


def agent_type_name(raw: object) -> str | None:
    """The subagent type sent: lower-cased when it is a slug (``:`` allowed), ``other`` when not, ``None`` if absent."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    name = raw.strip().lower()
    return name if AGENT_TYPE.match(name) else OTHER


# -- paths -------------------------------------------------------------------------------------------


def is_secret_name(path: str) -> bool:
    """Whether any segment of *path* matches :data:`SECRET_NAME_PATTERNS` (case-insensitive)."""
    for segment in path.split("/"):
        lowered = segment.lower()
        if any(fnmatch.fnmatchcase(lowered, pattern) for pattern in SECRET_NAME_PATTERNS):
            return True
    return False


def safe_relative_path(path: object) -> str | None:
    """*path* when it may be sent as a repository-relative path (see the module docs), else ``None``."""
    if not isinstance(path, str) or not 1 <= len(path) <= MAX_PATH:
        return None
    if path.startswith(("/", "~", "\\")) or "\\" in path or ":" in path or _UNSAFE.search(path):
        return None
    segments = path.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        return None
    if is_secret_name(path):
        return None
    return path


class PathResolver:
    """Repository-relative paths of edited files, from the git top level of each working directory.

    *toplevel* gives the top level of the repository a working directory is in (``None``: not in one);
    it is asked once per working directory. *excluded* says whether a (resolved) path lies in an
    ``exclude_paths`` directory. A file is named only when it belongs to the very repository of the
    working directory: no directory between the file and the top level may hold a ``.git`` entry (a
    submodule, a nested clone or worktree is another repository, whose level was not checked), and the
    resolved file must not be excluded.
    """

    def __init__(self, toplevel: Callable[[str], str | None], excluded: Callable[[str], bool] | None = None) -> None:
        self._toplevel = toplevel
        self._excluded = excluded or (lambda path: False)
        self._tops: dict[str, str | None] = {}
        self._nested: dict[str, bool] = {}

    def top(self, cwd: str) -> str | None:
        if cwd not in self._tops:
            found = self._toplevel(cwd)
            self._tops[cwd] = os.path.realpath(found) if found else None
        return self._tops[cwd]

    def _in_nested_repository(self, real: str, top: str) -> bool:
        """Whether a directory between *real* (excluded) and *top* (excluded) is another repository."""
        directory = os.path.dirname(real)
        checked: list[str] = []
        nested = False
        while directory != top and directory.startswith(top + os.sep):
            if directory in self._nested:
                nested = self._nested[directory]
                break
            checked.append(directory)
            if os.path.lexists(os.path.join(directory, ".git")):
                nested = True
                break
            directory = os.path.dirname(directory)
        for seen in checked:
            self._nested[seen] = nested
        return nested

    def relative(self, cwd: str | None, path: object) -> str | None:
        """The path to name *path* by, relative to the repository of *cwd*; ``None``: count it, do not name it."""
        if not cwd or not isinstance(path, str) or not path or _UNSAFE.search(path):
            return None
        if path.startswith("~") or not os.path.isabs(cwd):
            return None
        top = self.top(cwd)
        if top is None:
            return None
        full = path if os.path.isabs(path) else os.path.join(cwd, path)
        real = os.path.realpath(full)
        try:
            if os.path.commonpath([real, top]) != top:
                return None
        except ValueError:  # another drive
            return None
        relative = os.path.relpath(real, top)
        if relative == "." or relative.startswith(".." + os.sep) or relative == "..":
            return None
        if self._excluded(real) or self._in_nested_repository(real, top):
            return None
        return safe_relative_path(relative.replace(os.sep, "/"))


# -- commits -----------------------------------------------------------------------------------------


def looks_secret(text: str) -> bool:
    """Whether *text* looks like it holds a credential (a token, a key, a password, a URL with a login)."""
    if _SECRET_VALUE.search(text):
        return True
    for run in _RANDOM_RUN.findall(text):
        if re.search(r"[A-Z]", run) and re.search(r"[a-z]", run) and re.search(r"[0-9]", run):
            return True
    # A long hex run that is not a commit SHA (40 or 64), or a long lower-case run with digits: a key.
    for run in re.findall(r"[0-9a-fA-F]{32,}", text):
        if len(run) not in (40, 64):
            return True
    for run in re.findall(r"[a-z0-9]{32,}", text):
        if re.search(r"[0-9]", run) and re.search(r"[g-z]", run):
            return True
    return False


def _clean(text: object, limit: int) -> str | None:
    if not isinstance(text, str):
        return None
    cleaned = " ".join(_UNSAFE.sub(" ", text).split())[:limit].strip()
    if not cleaned or looks_secret(cleaned) or looks_secret(text):
        return None
    return cleaned


def clean_subject(text: object) -> str | None:
    """A commit subject as sent: one line, no control or bidi characters, at most 200 characters; else ``None``."""
    return _clean(text, MAX_SUBJECT)


def clean_branch(ref: object) -> str | None:
    """The branch of a ``refs/heads/...`` ref as sent (other refs, odd or secret-looking names: ``None``)."""
    if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
        return None
    name = ref[len("refs/heads/") :]
    if not name or len(name) > MAX_BRANCH or _UNSAFE.search(name) or " " in name:
        return None
    return _clean(name, MAX_BRANCH)


# -- what an adapter may keep ------------------------------------------------------------------------


@dataclass(frozen=True)
class NameDetail:
    """What an adapter may keep of a tool call for level ``names``; on :attr:`SourceFile.detail`.

    ``allows(cwd, repo_url)`` says whether the session's repository may be reported at level
    ``names`` or higher (an unknown repository never may); adapters keep nothing for any other
    session. ``commands`` is the allow-list of program names, ``paths`` names edited files.
    ``fingerprint`` changes whenever what would be kept changes, so cached parses are redone.
    """

    commands: frozenset[str]
    allows: Callable[[str | None, str | None], bool]
    paths: PathResolver
    fingerprint: str
