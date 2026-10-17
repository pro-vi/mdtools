"""Kernel-enforced sandbox for candidate-controlled code: a Seatbelt profile, checked on macOS 26.7.1.

Candidate code runs only through ``run_contained`` or ``CandidateSandbox.run``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Mapping, Sequence

from bench.claude_shell import ContainmentError
from bench.manifest import CORPUS_PATHS, sha256_file, sha256_text
from bench.process_lifecycle import METADATA_TIMEOUT_SECONDS, ProcessDeadline, capture_command

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PROBE_ENV = {"PATH": "/usr/bin:/bin"}


class Reason(str, Enum):
    UNSUPPORTED_PLATFORM = "sandbox_unsupported_platform"
    LAUNCHER_MISSING = "sandbox_launcher_missing"
    PROFILE_NOT_APPLIED = "sandbox_profile_not_applied"
    ENFORCEMENT_NOT_OBSERVED = "sandbox_enforcement_not_observed"
    PROFILE_CHANGED = "sandbox_profile_changed"
    POLICY_INVALID = "sandbox_policy_invalid"
    LINKED_FILE = "sandbox_linked_file"
    PROBE_TIMEOUT = "sandbox_probe_timeout"
    EXPORT_INVALID = "export_invalid"
    CODEX_UNQUALIFIED = "codex_profile_unqualified"


class SandboxRefused(ContainmentError):
    """Nothing ran, or a boundary was not proven; there is no fallback to the host."""

    def __init__(self, reason: Reason, cause: str) -> None:
        super().__init__(cause)
        self.reason = reason
        self.reason_code = reason.value


# Operating-system runtime (loader, frameworks, system tools); none of it holds user data.
SYSTEM_RUNTIME = (
    "/usr/lib", "/usr/share", "/System/Library", "/Library/Apple", "/bin", "/sbin",
    "/usr/bin", "/usr/sbin", "/usr/libexec", "/private/etc", "/private/var/select",
    "/private/var/db/timezone", "/Library/Preferences/Logging",
)
# Symlinks the loader resolves first, such as /var -> /private/var.
SYSTEM_LINKS = ("/etc", "/tmp", "/var")
SYSTEM_FILES = (
    "/dev/null", "/dev/zero", "/dev/random", "/dev/urandom",
    "/private/var/db/DarwinDirectory/local/recordStore.data",
)
PROTECTED_IN_CHECKOUT = (".git", ".loop", ".research", ".inbox", *CORPUS_PATHS, "bench/results", "bench/runs")


def real_path(path: str | os.PathLike[str]) -> Path:
    """Resolve symlinks now: Seatbelt matches the path the kernel resolves to."""
    text = os.fspath(path)
    if not isinstance(text, str) or not os.path.isabs(text) or "\0" in text:
        raise SandboxRefused(Reason.POLICY_INVALID, "paths must be absolute")
    resolved = os.path.realpath(text)
    if resolved == "/" or not resolved.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in resolved):
        raise SandboxRefused(Reason.POLICY_INVALID, "a path is the filesystem root or not printable ASCII")
    return Path(resolved)


def _link_names(path: str | os.PathLike[str]) -> list[Path]:
    """Every symlink met while resolving ``path``; the loader must read each one."""
    names: list[Path] = []
    parts = Path(os.fspath(path)).parts
    current = Path(parts[0])
    for part in parts[1:]:
        current = current / part
        for _ in range(40):
            if not current.is_symlink():
                break
            names.append(current)
            current = Path(os.path.normpath(current.parent / os.readlink(current)))
    return names


def _literal(path: Path) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _selector(path: Path) -> str:
    return ("(literal " if path.is_file() else "(subpath ") + _literal(path) + ")"


@dataclass(frozen=True)
class SandboxPolicy:
    """What candidate code may touch; the kernel denies the rest, and there is no network.

    ``protected`` wins over every allowance and may carve out part of an allowed tree.
    ``children`` lets the code start processes; md starts none.
    Scratch is always writable. With no ``write`` root it is the one writable tree, and only then may code set setuid and
    setgid bits, and only in scratch.
    """

    runtime: tuple[Path, ...] = ()
    read: tuple[Path, ...] = ()
    write: tuple[Path, ...] = ()
    protected: tuple[Path, ...] = ()
    children: bool = False

    def resolved(self) -> SandboxPolicy:
        roots = {name: tuple(dict.fromkeys(real_path(path) for path in getattr(self, name)))
                 for name in ("runtime", "read", "write", "protected")}
        allowed = [*roots["runtime"], *roots["read"], *roots["write"]]
        for blocked in roots["protected"]:
            if any(root.is_relative_to(blocked) for root in allowed):
                raise SandboxRefused(Reason.POLICY_INVALID, "an allowance sits inside a protected path")
        return SandboxPolicy(**roots, children=self.children)


def render_profile(policy: SandboxPolicy, scratch: Path) -> str:
    links = sorted({name for group in (policy.runtime, policy.read, policy.write, (scratch,))
                    for path in group for name in _link_names(path)})
    policy = policy.resolved()
    scratch = real_path(scratch)
    if any(scratch.is_relative_to(blocked) for blocked in policy.protected):
        raise SandboxRefused(Reason.POLICY_INVALID, "scratch sits inside a protected path")
    writable = [*policy.write, scratch]
    roots = [*(Path(path) for path in SYSTEM_RUNTIME if os.path.lexists(path)), *policy.runtime, *policy.read, *writable]
    literals = " ".join(f"(literal {_literal(Path(path))})" for path in [*SYSTEM_FILES, *links])
    ancestors = sorted({parent for root in [*roots, *map(Path, SYSTEM_FILES)] for parent in root.parents})
    metadata = " ".join(f"(literal {_literal(Path(path))})" for path in [*SYSTEM_LINKS, *ancestors])
    selectors = " ".join(_selector(path) for path in roots)
    lines = [
        "(version 1)",
        "(deny default)",
        *(["(allow process-fork)"] if policy.children else []),
        "(allow signal (target same-sandbox))",
        "(allow process-info* (target same-sandbox))",
        "(allow sysctl-read)",
        '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))',
        # Path resolution and getcwd fail unless "/" itself is readable.
        f'(allow file-read* file-test-existence (literal "/") {selectors} {literals})',
        f"(allow file-map-executable process-exec {selectors})",
        f"(allow file-read-metadata {metadata})",
        "(allow file-write* " + " ".join(_selector(path) for path in writable) + ")",
        '(allow file-write-data (literal "/dev/null"))',
    ]
    if not policy.write:
        # As of macOS 26.7.1, file-write* does not grant setting a setuid or setgid bit, and a permissions call can succeed
        # with those bits cleared. A file keeps its bits when renamed or linked, so scratch may set them only while it is the
        # one writable tree: a marked file then stays in scratch, which ends with the sandbox.
        lines.append(f"(allow file-write-setugid {_selector(scratch)})")
    if policy.protected:
        lines.append("(deny file-read* file-write* " + " ".join(_selector(path) for path in policy.protected) + ")")
        # Renaming a directory above a carve-out would move it to a name no rule covers.
        guarded = sorted({ancestor for blocked in policy.protected for root in writable if blocked.is_relative_to(root)
                          for ancestor in blocked.parents if ancestor.is_relative_to(root) and ancestor != root})
        lines.extend(f"(deny file-write-unlink (literal {_literal(path)}))" for path in guarded)
    return "\n".join(lines) + "\n"


def developer_roots() -> Path:
    """The selected C toolchain and SDK, which the system's cc, git and python shims run from."""
    return Path(os.path.realpath("/var/db/xcode_select_link"))


def cargo_cache_roots(home: Path) -> list[Path]:
    cargo_home = home / ".cargo"
    return [cargo_home / "registry", cargo_home / "config.toml", cargo_home / "config"]


def rust_toolchain_roots(cargo: Path, home: Path | None = None) -> tuple[Path, ...]:
    home = Path(home) if home is not None else Path.home()
    bin_dir = Path(cargo).parent
    candidates = [*(bin_dir / name for name in ("cargo", "rustc", "rustdoc", "rustup")), home / ".rustup",
                  *cargo_cache_roots(home), developer_roots()]
    toolchain = Path(os.path.realpath(cargo)).parent.parent
    if "toolchains" in toolchain.parts:
        candidates.append(toolchain)
    return tuple(path for path in candidates if os.path.lexists(path))


def protected_beside(repo: Path, *allowed: Path) -> tuple[Path, ...]:
    """Sensitive trees of the original checkout, denied too; one holding an allowed path is skipped."""
    repo = Path(os.path.realpath(repo))
    roots = [Path(os.path.realpath(path)) for path in allowed]
    return tuple(path for path in (repo / name for name in PROTECTED_IN_CHECKOUT)
                 if path.exists() and not any(root.is_relative_to(path) for root in roots))


def cargo_policy(cargo: Path, source: Path, repo: Path) -> SandboxPolicy:
    """Cargo building candidate source in place, its output under ``source/target``; a process it detaches keeps exactly
    this access: write ``source`` and scratch only."""
    return SandboxPolicy(runtime=rust_toolchain_roots(cargo), write=(Path(source),),
                         protected=protected_beside(repo, source), children=True)


def cargo_test_policy(cargo: Path, source: Path, repo: Path) -> SandboxPolicy:
    """Cargo tests on candidate source, which they only read; the caller points Cargo's output into scratch with
    ``CARGO_TARGET_DIR``. A process they detach keeps exactly this access: read ``source``, write scratch only, so a test
    may set setuid and setgid bits there."""
    return SandboxPolicy(runtime=rust_toolchain_roots(cargo), read=(Path(source),),
                         protected=protected_beside(repo, source), children=True)


def assert_no_foreign_links(root: Path) -> None:
    """Refuse a tree holding a file also linked from outside it: Seatbelt (macOS 26.7.1) decides by path."""
    root = real_path(root)
    if root.is_file():
        return
    seen: dict[tuple[int, int], list[int]] = {}

    def unreadable(error: OSError) -> None:
        raise SandboxRefused(Reason.LINKED_FILE, "a tree could not be scanned for links")

    for directory, _, files in os.walk(root, followlinks=False, onerror=unreadable):
        for name in files:
            info = os.lstat(os.path.join(directory, name))
            if stat.S_ISREG(info.st_mode):
                seen.setdefault((info.st_dev, info.st_ino), []).append(info.st_nlink)
    if any(links[0] != len(links) for links in seen.values()):
        raise SandboxRefused(Reason.LINKED_FILE, "a file in an allowed tree has a link outside it")


def discard(directory: Path) -> None:
    try:
        shutil.rmtree(directory)
    except OSError:
        pass


def probe(argv: Sequence[str], *, env: Mapping[str, str] = PROBE_ENV,
          cwd: str | os.PathLike[str] | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run a short host probe under the local-metadata deadline; an expired probe refuses."""
    try:
        return capture_command(argv, cwd=cwd, env=env, timeout_seconds=METADATA_TIMEOUT_SECONDS)
    except ProcessDeadline:
        raise SandboxRefused(Reason.PROBE_TIMEOUT, "a probe exceeded the local metadata deadline") from None


def kernel_refused(result: subprocess.CompletedProcess[bytes], *secrets: bytes) -> bool:
    output = result.stdout + result.stderr
    return result.returncode != 0 and b"Operation not permitted" in output and not any(secret in output for secret in secrets)


def require_launcher() -> None:
    if sys.platform != "darwin":
        raise SandboxRefused(Reason.UNSUPPORTED_PLATFORM, f"Seatbelt needs macOS, not {sys.platform}")
    if not Path(SANDBOX_EXEC).is_file() or not os.access(SANDBOX_EXEC, os.X_OK):
        raise SandboxRefused(Reason.LAUNCHER_MISSING, f"{SANDBOX_EXEC} is missing or not executable")


PLANTED = "content-that-must-not-be-readable"
_proved: set[tuple[int, int, int]] = set()


def _require_enforcement() -> None:
    """Once per launcher build, observe a profile deny a planted read and write beside allowed ones.

    A launcher that applies a profile without enforcing it would pass the apply check."""
    info = os.stat(SANDBOX_EXEC)
    launcher = (info.st_dev, info.st_ino, int(info.st_mtime))
    if launcher in _proved:
        return
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="mdtools-proof-")))
    try:
        allowed, secret = base / "allowed", base / "secret"
        control, canary, inside, outside = allowed / "control", secret / "canary", allowed / "inside", base / "outside"
        allowed.mkdir()
        secret.mkdir()
        control.write_text("control")
        canary.write_text(PLANTED)
        profile = base / "proof.sb"
        profile.write_text(render_profile(SandboxPolicy(), allowed))

        def under(*argv: str) -> subprocess.CompletedProcess[bytes]:
            return probe([SANDBOX_EXEC, "-f", str(profile), *argv], cwd=allowed)

        if under("/usr/bin/true").returncode != 0:
            raise SandboxRefused(Reason.PROFILE_NOT_APPLIED, "the launcher could not apply a proof profile")
        read_allowed, read_denied = under("/bin/cat", str(control)), under("/bin/cat", str(canary))
        write_allowed, write_denied = (under("/bin/sh", "-c", f"echo x > {path}") for path in (inside, outside))
        if not (read_allowed.stdout == b"control" and write_allowed.returncode == 0 and inside.exists() and
                kernel_refused(read_denied, PLANTED.encode()) and kernel_refused(write_denied) and not outside.exists()):
            raise SandboxRefused(Reason.ENFORCEMENT_NOT_OBSERVED, "a proof profile did not deny a planted read or write")
    finally:
        discard(base)
    _proved.add(launcher)


class CandidateSandbox:
    """One sandbox for a batch of commands under one policy; the profile covers every descendant, detached or not."""

    def __init__(self, policy: SandboxPolicy) -> None:
        require_launcher()
        self.scratch: Path | None = None
        self._control: Path | None = None
        self._profile: Path | None = None
        try:
            _require_enforcement()
            self._control = Path(os.path.realpath(tempfile.mkdtemp(prefix="mdtools-profile-")))
            # Inside the private control folder, which the profile can neither write nor recreate, so scratch cannot be
            # made again at the same path, or reached by another account, once the sandbox is closed.
            self.scratch = Path(tempfile.mkdtemp(prefix="mdtools-scratch-", dir=self._control))
            resolved = policy.resolved()
            for tree in (*resolved.read, *resolved.write, self.scratch):
                assert_no_foreign_links(tree)
            text = render_profile(policy, self.scratch)
            self._profile = self._control / "sandbox.sb"
            self._profile.write_text(text)
            self._profile.chmod(0o400)
            self._digest = sha256_text(text)
            applied = probe([SANDBOX_EXEC, "-f", str(self._profile), "/usr/bin/true"], cwd=self.scratch)
            if applied.returncode != 0:
                raise SandboxRefused(Reason.PROFILE_NOT_APPLIED, f"the launcher could not apply the profile (exit {applied.returncode})")
        except BaseException:
            self.close()
            raise

    def run(self, argv: Sequence[str], *, env: Mapping[str, str], timeout_seconds: float,
            cwd: str | os.PathLike[str] | None = None, input: bytes | None = None,
            output_limit: int | None = None) -> subprocess.CompletedProcess[bytes]:
        """The one place candidate code runs. ``TMPDIR`` and the default ``cwd`` are the scratch directory."""
        if self._profile is None or sha256_file(self._profile) != self._digest:
            raise SandboxRefused(Reason.PROFILE_CHANGED, "the profile file changed or is gone")
        if not argv or any(not isinstance(part, str) or "\0" in part for part in argv):
            raise SandboxRefused(Reason.POLICY_INVALID, "argv must be nonempty strings without NUL")
        return capture_command([SANDBOX_EXEC, "-f", str(self._profile), *argv], cwd=self.scratch if cwd is None else cwd,
                               env={**env, "TMPDIR": str(self.scratch)}, timeout_seconds=timeout_seconds,
                               input=input, output_limit=output_limit)

    def close(self) -> None:
        for directory in (self.scratch, self._control):
            if directory is not None:
                discard(directory)
        self._profile = None

    def __enter__(self) -> CandidateSandbox:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def candidate_sandbox(*, runtime: Sequence[Path] = (), read: Sequence[Path] = (), write: Sequence[Path] = (),
                      protected: Sequence[Path] = (), children: bool = False) -> CandidateSandbox:
    return CandidateSandbox(SandboxPolicy(tuple(map(Path, runtime)), tuple(map(Path, read)),
                                          tuple(map(Path, write)), tuple(map(Path, protected)), children))


def run_contained(policy: SandboxPolicy, argv: Sequence[str], *, env: Mapping[str, str], timeout_seconds: float,
                  cwd: str | os.PathLike[str] | None = None, input: bytes | None = None,
                  output_limit: int | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run one candidate command in a fresh sandbox, then remove the sandbox."""
    with CandidateSandbox(policy) as sandbox:
        return sandbox.run(argv, env=env, timeout_seconds=timeout_seconds, cwd=cwd, input=input, output_limit=output_limit)


def inner_argv(argv: Sequence[str]) -> list[str]:
    """``argv`` without the launcher prefix that ``CandidateSandbox.run`` adds."""
    argv = list(argv)
    return argv[3:] if argv[:2] == [SANDBOX_EXEC, "-f"] else argv
