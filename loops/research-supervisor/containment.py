"""The run agent's file access: its product export and its Codex permission profile.

The export is the only source tree the run agent may touch. The profile is checked with
Codex's own sandbox command (Codex 0.162.0, macOS 26.7.1).
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import Mapping, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bench.candidate_sandbox import (Reason, SandboxRefused, cargo_cache_roots, developer_roots, discard,
                                     kernel_refused, probe, real_path)
from bench.command_policy import DEVELOPMENT_EXTRA_PATHS, PACKAGE_SOURCE_PATHS, tomllib
from bench.manifest import sha256_file

CODEX_VERSION = "0.162.0"

# The paths a development build exports plus the changelog and licence: the package's include list.
PRODUCT_ALLOWLIST = (*PACKAGE_SOURCE_PATHS, *DEVELOPMENT_EXTRA_PATHS, "CHANGELOG.md", "LICENSE")
FORBIDDEN_COMPONENTS = frozenset((
    ".git", ".gitmodules", ".gitattributes", ".gitignore", ".loop", ".research", ".inbox", ".claude",
    "expected", "results", "runs", "target",
))
MAX_EXPORT_BYTES = 256 * 1024 * 1024


def product_archive_argv(revision: str) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise SandboxRefused(Reason.EXPORT_INVALID, "revision must be a full commit id")
    return ["git", "archive", "--format=tar", revision, "--", *PRODUCT_ALLOWLIST]


def _listed(relative: str, *, directory: bool) -> bool:
    return any(relative == entry or relative.startswith(entry + "/") or (directory and entry.startswith(relative + "/"))
               for entry in PRODUCT_ALLOWLIST)


def check_product_path(relative: str, *, directory: bool = False) -> None:
    """Refuse a path that is not a clean relative name inside the product allowlist."""
    parts = relative.split("/")
    if (any(part in ("", ".", "..") for part in parts) or FORBIDDEN_COMPONENTS.intersection(parts) or
            not _listed(relative, directory=directory)):
        raise SandboxRefused(Reason.EXPORT_INVALID, "an entry is outside the product allowlist")


def export_product(archive: bytes, destination: Path) -> dict[str, str]:
    """Write a fresh tree of allowlisted regular files from an untrusted archive; return ``{path: sha256}``."""
    destination = Path(destination)
    if not destination.is_absolute():
        raise SandboxRefused(Reason.EXPORT_INVALID, "destination must be absolute")
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        _extract(archive, destination)
        return verify_export(destination)
    except BaseException:
        discard(destination)  # never leave a partial tree for the run agent
        raise


def _extract(archive: bytes, destination: Path) -> None:
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            for member in bundle.getmembers():
                check_product_path(member.name.rstrip("/"), directory=member.isdir())
                target = destination / member.name
                if member.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                elif member.isreg():
                    total += member.size
                    if total > MAX_EXPORT_BYTES:
                        raise SandboxRefused(Reason.EXPORT_INVALID, "export exceeds its size limit")
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    with os.fdopen(os.open(target, flags, 0o700 if member.mode & 0o111 else 0o600), "wb") as handle:
                        shutil.copyfileobj(bundle.extractfile(member), handle)
                else:
                    raise SandboxRefused(Reason.EXPORT_INVALID, "only regular files are exported")
    except (tarfile.TarError, OSError) as error:
        raise SandboxRefused(Reason.EXPORT_INVALID, f"the archive could not be extracted ({type(error).__name__})") from None


def verify_export(root: Path) -> dict[str, str]:
    root = Path(root)
    manifest: dict[str, str] = {}
    for directory, names, files in os.walk(root, followlinks=False):
        for name in [*names, *files]:
            path = Path(directory) / name
            info = os.lstat(path)
            relative = path.relative_to(root).as_posix()
            if stat.S_ISDIR(info.st_mode):
                check_product_path(relative, directory=True)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise SandboxRefused(Reason.EXPORT_INVALID, "an export entry is a link or special file")
            check_product_path(relative)
            manifest[relative] = sha256_file(path)
    return manifest


PROFILE_NAME = "mdtools-run"
# Features that open a route past the profile's file rules, or ask for more permission, as of
# Codex 0.162.0 (`codex features list`); the goal tools stay enabled. ``memories`` is the extraction and
# consolidation of memory files, which the run agent must neither read nor write.
CLOSED_FEATURES = (
    "apps", "browser_use", "browser_use_external", "browser_use_full_cdp_access", "computer_use",
    "exec_permission_approvals", "hooks", "image_generation", "memories", "multi_agent", "multi_agent_v2",
    "network_proxy", "plugin_sharing", "plugins", "remote_plugin", "request_permissions_tool",
    "skill_mcp_dependency_install", "tool_suggest",
)
# The ``[memories]`` switches the run session turns off (as of Codex 0.162.0: ``MemoriesToml``, codex-rs/config/src/types.rs).
MEMORY_SWITCHES = ("generate_memories", "use_memories", "dedicated_tools")
_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# As of Codex 0.162.0 a ``$`` followed by a letter, a digit, ``_``, ``-`` or ``:`` in the text of a user message starts a tool
# mention, and the name runs on through those characters (``extract_tool_mentions``, codex-rs/skills/src/mentions.rs). The turn then
# loads the file of an enabled host skill of that name whatever ``skills.include_instructions`` says
# (``collect_explicit_skill_mentions``, codex-rs/skills/src/selection.rs; ``run_turn``, codex-rs/core/src/session/turn.rs). Codex
# skips a few names that are common environment variables (``$HOME``); this check does not copy that list and refuses those too.
_MENTION_TOKEN = re.compile(r"\$[A-Za-z0-9_:-]")
# Environment names go into ``include_only``, whose patterns are case-insensitive globs: only a plain name is exact.
ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# As of Codex 0.162.0 the `:minimal` defaults also grant read and write here unless denied.
IMPLICIT_SCRATCH = ("/private/tmp", "/private/var/tmp")


def _toml(text: str) -> str:
    if not text.isascii() or any(ord(char) < 32 for char in text):
        raise SandboxRefused(Reason.POLICY_INVALID, "profile text must be printable ASCII")
    return json.dumps(text)


def mention_token(text: str) -> bool:
    """Whether ``text`` holds a token that Codex 0.162.0 would read as a skill mention. The run's own inputs (its Goal objective and
    first message, with every path they name) are refused when it does, never rewritten."""
    return _MENTION_TOKEN.search(text) is not None


def rust_agent_runtime(cargo: Path, home: Path | None = None) -> tuple[tuple[Path, ...], Path]:
    """Read-only roots and bin directory of the toolchain the rustup shims select (Codex 0.162.0 grants a
    read entry's symlink target, never the link, so the shims themselves cannot run)."""
    home = Path(home) if home is not None else Path.home()
    real = Path(os.path.realpath(cargo))
    if "toolchains" not in real.parts:
        which = probe([str(Path(cargo).parent / "rustup"), "which", "cargo"], env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
                      cwd=home)
        if which.returncode != 0:
            raise SandboxRefused(Reason.POLICY_INVALID, "the active toolchain could not be resolved")
        real = Path(os.path.realpath(which.stdout.decode().strip()))
    toolchain = real.parent.parent
    roots = [toolchain, *cargo_cache_roots(home), developer_roots()]
    return tuple(path for path in roots if os.path.lexists(path)), toolchain / "bin"


def run_profile_name(request_sha256: str) -> str:
    """The permission-profile name of one run session. Configuration tables merge by name (Codex 0.162.0,
    ``codex-rs/config/src/merge.rs``), so a profile of the same name in the user's own configuration would add its
    entries to this one; a name derived from the request identity is one no inherited profile has."""
    if not re.fullmatch(r"[0-9a-f]{64}", request_sha256):
        raise SandboxRefused(Reason.POLICY_INVALID, "a profile name derives from a request digest")
    return f"{PROFILE_NAME}-{request_sha256[:16]}"


def run_agent_config(*, export: Path, scratch: Path, runtime: Sequence[Path] = (),
                     protected: Sequence[Path] = (), environment: Mapping[str, str] | None = None, profile: str) -> str:
    """The Codex ``config.toml`` for the run session: default-deny, writes to ``export`` and ``scratch``
    only, ``protected`` unreadable, no approval, no network, ``environment`` as the whole environment, legacy
    ``notify`` command off, memories off, no walk up to the ancestors' project files and the skills catalog and the bundled skills
    off (not a disable of every skill: see ``mention_token``). ``include_only`` names exactly the environment: it runs after the
    configured ``set`` of every layer, so an inherited entry outside the list cannot reach a command."""
    if _PROFILE.fullmatch(profile) is None:
        raise SandboxRefused(Reason.POLICY_INVALID, "the profile name is not a plain name")
    names = sorted((environment or {}))
    if not names or any(ENVIRONMENT_NAME.fullmatch(name) is None for name in names):
        raise SandboxRefused(Reason.POLICY_INVALID, "the environment must name plain variables, and at least one")
    export, scratch = real_path(export), real_path(scratch)
    runtime_roots = tuple(dict.fromkeys(real_path(path) for path in runtime))
    blocked = tuple(dict.fromkeys(real_path(path) for path in protected))
    writable = (export, scratch)
    shared = tuple(Path(path) for path in IMPLICIT_SCRATCH)
    if export.is_relative_to(scratch) or scratch.is_relative_to(export):
        raise SandboxRefused(Reason.POLICY_INVALID, "export and scratch overlap")
    for root in (*runtime_roots, *writable):
        if any(root.is_relative_to(tmp) for tmp in shared):
            raise SandboxRefused(Reason.POLICY_INVALID, "an allowance sits in a shared temporary directory")
        if any(root.is_relative_to(hidden) or hidden.is_relative_to(root) for hidden in blocked):
            raise SandboxRefused(Reason.POLICY_INVALID, "an allowance overlaps a protected path")
    entries = [(":minimal", "read"), *((str(path), "read") for path in runtime_roots),
               *((str(path), "write") for path in writable),
               *((str(path), "deny") for path in blocked), *((str(path), "deny") for path in shared)]
    lines = [
        "# Generated for one run session. Reads and writes are default-deny.",
        f"default_permissions = {_toml(profile)}",
        'approval_policy = "never"',
        'web_search = "disabled"',
        "allow_login_shell = false",
        "notify = []",
        # An empty list of root markers turns off the walk up from the working directory: no ancestor's project configuration,
        # instruction files or skills directory is read (as of Codex 0.162.0: ``codex-rs/config/src/loader/mod.rs``,
        # ``discover_project_root``; ``codex-rs/core/src/agents_md.rs``; ``codex-rs/ext/skills/src/host_roots.rs``).
        "project_root_markers = []",
        "", "[memories]", *(f"{name} = false" for name in MEMORY_SWITCHES),
        # The catalog is not rendered into the model's context and the bundled skills are off. That does not disable host skills: a
        # ``$name`` in a user message still loads an enabled one (``mention_token``), so every input of the run is checked for such a
        # token, and the skill files stay outside the agent's read roots.
        "", "[skills]", "include_instructions = false", "", "[skills.bundled]", "enabled = false",
        "", "[shell_environment_policy]", 'inherit = "none"', "experimental_use_profile = false",
        "include_only = [" + ", ".join(_toml(name) for name in names) + "]",
        "set = {" + ", ".join(f"{_toml(key)} = {_toml(value)}" for key, value in sorted((environment or {}).items())) + "}",
        "", f"[permissions.{profile}]", 'description = "mdtools run agent: product export and scratch only"',
        "", f"[permissions.{profile}.filesystem]",
        *(f"{_toml(path)} = {_toml(access)}" for path, access in entries),
        "", f"[permissions.{profile}.network]", "enabled = false",
        "", "[features]", *(f"{name} = false" for name in sorted(CLOSED_FEATURES)),
    ]
    return "\n".join(lines) + "\n"


def selected_profile(config: str) -> str:
    """The profile a generated configuration selects, read back from the text itself, so a probe and a launch cannot name a
    different one than the file defines."""
    try:
        document = tomllib.loads(config)
    except ValueError:
        raise SandboxRefused(Reason.POLICY_INVALID, "the generated configuration is not TOML") from None
    name, profiles = document.get("default_permissions"), document.get("permissions")
    if type(name) is not str or not isinstance(profiles, dict) or name not in profiles:
        raise SandboxRefused(Reason.POLICY_INVALID, "the configuration selects no profile it defines")
    return name


def qualify_run_agent_config(config: str, *, export: Path, scratch: Path, protected_probe: Path,
                             codex: str = "codex", home: Path | None = None,
                             overrides: Sequence[str] = ()) -> dict[str, bool]:
    """Check the installed Codex enforces ``config``, starting no model session.

    By default the profile is the one in ``config``, written to a throwaway Codex home. With ``home`` and ``overrides`` the
    probe instead runs against that existing home with each ``key=TOML-value`` override given as ``-c``: the same
    configuration layers and override vector a session consumes, and the home is neither written nor removed here.
    ``--include-managed-config`` makes the probe apply the machine's managed requirements, as a session does; without it
    a profile probe ignores them (Codex 0.162.0, ``codex-rs/cli/src/debug_sandbox.rs``). A denial counts only when the
    probe fails with the kernel's "Operation not permitted".
    """
    export, scratch, protected_probe = real_path(export), real_path(scratch), real_path(protected_probe)
    profile = selected_profile(config)
    executable = shutil.which(codex)
    if executable is None:
        raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "codex is not installed")
    export_file, scratch_file = export / ".probe", scratch / ".probe"
    outside_file, shared_file = export.parent / ".outside-probe", Path("/private/tmp/.mdtools-probe")
    flags = [argument for override in overrides for argument in ("-c", override)]
    if (home is None) != (not flags):
        raise SandboxRefused(Reason.POLICY_INVALID, "a probe of an existing home needs its override vector")
    listener = socket.socket()
    probe_home = Path(os.path.realpath(tempfile.mkdtemp(prefix="mdtools-codex-"))) if home is None else Path(home)
    try:
        if home is None:
            (probe_home / "config.toml").write_text(config)
        environment = {"PATH": "/usr/bin:/bin", "HOME": str(probe_home if home is None else Path.home()),
                       "CODEX_HOME": str(probe_home)}

        def codex_run(*argv: str) -> subprocess.CompletedProcess[bytes]:
            return probe([executable, *flags, *argv], env=environment, cwd=export)

        version = codex_run("--version")
        if version.returncode != 0 or version.stdout.decode().split()[-1:] != [CODEX_VERSION]:
            raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "codex version is not " + CODEX_VERSION)
        features = codex_run("features", "list")
        state = {row.split()[0]: row.split()[-1] for row in features.stdout.decode().splitlines() if row.strip()}
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        connect = ("/usr/bin/nc", "-vz", "-w", "2", "127.0.0.1", str(listener.getsockname()[1]))

        def sandboxed(*command: str) -> subprocess.CompletedProcess[bytes]:
            return codex_run("sandbox", "-P", profile, "--include-managed-config", "-C", str(export), "--", *command)

        def allowed(*command: str) -> bool:
            return sandboxed(*command).returncode == 0

        def denied(*command: str) -> bool:
            return kernel_refused(sandboxed(*command))

        def write(path: Path) -> tuple[str, ...]:
            return "/bin/sh", "-c", f"echo x > {path}"

        observed = {
            "features_closed": features.returncode == 0 and all(state.get(name) == "false" for name in CLOSED_FEATURES),
            "export_writable": allowed(*write(export_file)),
            "scratch_writable": allowed(*write(scratch_file)),
            "outside_not_writable": denied(*write(outside_file)),
            "shared_tmp_not_writable": denied(*write(shared_file)),
            "protected_not_readable": denied("/bin/cat", str(protected_probe)),
            "network_reachable_without_profile": probe(connect).returncode == 0,
            "network_not_reachable": denied(*connect),
        }
    finally:
        listener.close()
        if home is None:
            discard(probe_home)
        for leftover in (export_file, scratch_file, outside_file, shared_file):
            leftover.unlink(missing_ok=True)
    if not all(observed.values()):
        raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "the profile failed: " + ", ".join(name for name, ok in observed.items() if not ok))
    return observed
