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
from bench.command_policy import DEVELOPMENT_EXTRA_PATHS, PACKAGE_SOURCE_PATHS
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
# Codex 0.162.0 (`codex features list`); the goal tools stay enabled.
CLOSED_FEATURES = (
    "apps", "browser_use", "browser_use_external", "browser_use_full_cdp_access", "computer_use",
    "exec_permission_approvals", "hooks", "image_generation", "multi_agent", "multi_agent_v2", "network_proxy",
    "plugin_sharing", "plugins", "remote_plugin", "request_permissions_tool", "skill_mcp_dependency_install",
    "tool_suggest",
)
# As of Codex 0.162.0 the `:minimal` defaults also grant read and write here unless denied.
IMPLICIT_SCRATCH = ("/private/tmp", "/private/var/tmp")


def _toml(text: str) -> str:
    if not text.isascii() or any(ord(char) < 32 for char in text):
        raise SandboxRefused(Reason.POLICY_INVALID, "profile text must be printable ASCII")
    return json.dumps(text)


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


def run_agent_config(*, export: Path, scratch: Path, runtime: Sequence[Path] = (),
                     protected: Sequence[Path] = (), environment: Mapping[str, str] | None = None) -> str:
    """The Codex ``config.toml`` for the run session: default-deny, writes to ``export`` and ``scratch``
    only, ``protected`` unreadable, no approval, no network, ``environment`` as the whole environment."""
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
        f"default_permissions = {_toml(PROFILE_NAME)}",
        'approval_policy = "never"',
        'web_search = "disabled"',
        "allow_login_shell = false",
        "", "[shell_environment_policy]", 'inherit = "none"',
        "set = {" + ", ".join(f"{_toml(key)} = {_toml(value)}" for key, value in sorted((environment or {}).items())) + "}",
        "", f"[permissions.{PROFILE_NAME}]", 'description = "mdtools run agent: product export and scratch only"',
        "", f"[permissions.{PROFILE_NAME}.filesystem]",
        *(f"{_toml(path)} = {_toml(access)}" for path, access in entries),
        "", f"[permissions.{PROFILE_NAME}.network]", "enabled = false",
        "", "[features]", *(f"{name} = false" for name in sorted(CLOSED_FEATURES)),
    ]
    return "\n".join(lines) + "\n"


def qualify_run_agent_config(config: str, *, export: Path, scratch: Path, protected_probe: Path,
                             codex: str = "codex") -> dict[str, bool]:
    """Check the installed Codex enforces ``config``, starting no model session.

    A denial counts only when the probe fails with the kernel's "Operation not permitted".
    """
    export, scratch, protected_probe = real_path(export), real_path(scratch), real_path(protected_probe)
    executable = shutil.which(codex)
    if executable is None:
        raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "codex is not installed")
    export_file, scratch_file = export / ".probe", scratch / ".probe"
    outside_file, shared_file = export.parent / ".outside-probe", Path("/private/tmp/.mdtools-probe")
    listener = socket.socket()
    home = Path(os.path.realpath(tempfile.mkdtemp(prefix="mdtools-codex-")))
    try:
        (home / "config.toml").write_text(config)
        environment = {"PATH": "/usr/bin:/bin", "HOME": str(home), "CODEX_HOME": str(home)}

        def codex_run(*argv: str) -> subprocess.CompletedProcess[bytes]:
            return probe([executable, *argv], env=environment, cwd=export)

        version = codex_run("--version")
        if version.returncode != 0 or version.stdout.decode().split()[-1:] != [CODEX_VERSION]:
            raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "codex version is not " + CODEX_VERSION)
        features = codex_run("features", "list")
        state = {row.split()[0]: row.split()[-1] for row in features.stdout.decode().splitlines() if row.strip()}
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        connect = ("/usr/bin/nc", "-vz", "-w", "2", "127.0.0.1", str(listener.getsockname()[1]))

        def sandboxed(*command: str) -> subprocess.CompletedProcess[bytes]:
            return codex_run("sandbox", "-P", PROFILE_NAME, "-C", str(export), "--", *command)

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
        discard(home)
        for leftover in (export_file, scratch_file, outside_file, shared_file):
            leftover.unlink(missing_ok=True)
    if not all(observed.values()):
        raise SandboxRefused(Reason.CODEX_UNQUALIFIED, "the profile failed: " + ", ".join(name for name, ok in observed.items() if not ok))
    return observed
