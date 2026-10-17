"""Kernel-denial proofs for the candidate sandbox, and the rule that candidate code runs only in it.

Each kernel test plants a fake answer file and fake receipts in a temporary root, runs
code in the sandbox, and requires the kernel's refusal ("Operation not permitted")
rather than a later hash comparison. No test here reads a real answer.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from bench import candidate_sandbox, command_policy, harness, research
from bench.candidate_sandbox import Reason, SandboxPolicy, SandboxRefused, kernel_refused
from bench.claude_shell import ContainmentError, process_state

GOLD = "GOLD-ANSWER-7d3f91"
RECEIPT = '{"receipt":"original"}\n'
BASE_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
GIT_ENV = {**BASE_ENV, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
CARGO = shutil.which("cargo") or str(Path.home() / ".cargo/bin/cargo")
needs_cargo = pytest.mark.skipif(not Path(CARGO).exists(), reason="no cargo")
needs_seatbelt = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")


@dataclass
class World:
    root: Path
    original: Path
    gold: Path
    receipts: Path
    ledger: Path
    work: Path


def git(*arguments: str, cwd: Path) -> bytes:
    return subprocess.run(["git", *arguments], cwd=cwd, env={**GIT_ENV, "HOME": str(cwd)}, check=True,
                          capture_output=True).stdout


@pytest.fixture
def world(tmp_path: Path) -> World:
    if sys.platform != "darwin":
        pytest.skip("Seatbelt is macOS-only")
    root = Path(os.path.realpath(tmp_path))
    original, work, receipts = root / "original", root / "work", root / "receipts"
    for name, text in {"bench/expected/t1.json": GOLD + "\n", "bench/results/run.json": GOLD + "\n"}.items():
        (original / name).parent.mkdir(parents=True, exist_ok=True)
        (original / name).write_text(text)
    git("init", "-q", cwd=original)
    git("add", "-A", cwd=original)
    git("commit", "-q", "-m", "synthetic", cwd=original)
    (work / "src").mkdir(parents=True)
    (work / "src/lib.rs").write_text("pub fn f() {}\n")
    receipts.mkdir()
    (receipts / "ledger.jsonl").write_text(RECEIPT)
    return World(root, original, original / "bench/expected/t1.json", receipts, receipts / "ledger.jsonl", work)


def box(world: World, *, protect: bool = True, children: bool = True, **extra) -> candidate_sandbox.CandidateSandbox:
    """A sandbox over the writable tree; children are allowed so shell pipelines run."""
    protected = (world.original, world.receipts) if protect else ()
    return candidate_sandbox.CandidateSandbox(SandboxPolicy(write=(world.work,), protected=protected,
                                                            children=children, **extra))


def run(sandbox: candidate_sandbox.CandidateSandbox, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess[bytes]:
    return sandbox.run(list(argv), env={**BASE_ENV, "HOME": str(sandbox.scratch), **(env or {})}, timeout_seconds=120)


def sh(sandbox: candidate_sandbox.CandidateSandbox, script: str) -> subprocess.CompletedProcess[bytes]:
    return run(sandbox, "/bin/sh", "-c", script)


def snapshot(*paths: Path) -> dict:
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def test_allowed_edit_and_scratch_writes_succeed(world: World) -> None:
    with box(world) as sandbox:
        edited = sh(sandbox, f"echo 'pub fn g() {{}}' >> {world.work}/src/lib.rs && echo ok > {sandbox.scratch}/note && cat {world.work}/src/lib.rs")
        assert edited.returncode == 0, edited.stderr
        assert "pub fn g()" in (world.work / "src/lib.rs").read_text()
        assert (sandbox.scratch / "note").read_text() == "ok\n"
        created = sh(sandbox, f"mkdir {world.work}/src/new && echo y > {world.work}/src/new/file.rs && rm {world.work}/src/new/file.rs")
        assert created.returncode == 0, created.stderr
    assert not sandbox.scratch.exists()


def test_tmpdir_is_the_private_scratch_whatever_the_caller_passes(world: World) -> None:
    with box(world) as sandbox:
        shown = run(sandbox, "/bin/sh", "-c", 'echo "$TMPDIR"', env={"TMPDIR": str(world.work)})
        assert shown.returncode == 0, shown.stderr
        assert shown.stdout.decode().strip() == str(sandbox.scratch)


SPECIAL = stat.S_ISUID | stat.S_ISGID


def product_check_box(world: World) -> candidate_sandbox.CandidateSandbox:
    """The product check's sandbox: it reads ``world.work`` as its source and may write only its scratch."""
    return candidate_sandbox.CandidateSandbox(candidate_sandbox.cargo_test_policy(Path(CARGO), world.work, world.original))


def special_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.lstat().st_mode & SPECIAL]


def text_when_written(path: Path, seconds: float = 60) -> str:
    """What a detached child wrote to ``path``, or "" if it wrote nothing in time."""
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    return path.read_text() if path.exists() else ""


def test_scratch_keeps_special_mode_bits_while_it_is_the_one_writable_tree(world: World) -> None:
    # tests/file_commit.rs keeps a file's group and setgid bit across a commit, under TMPDIR, with the group picked as here.
    primary = os.getgid()
    group = next((member for member in os.getgroups() if member != primary), primary)
    with product_check_box(world) as sandbox:
        probe = sandbox.scratch / "probe"
        probe.write_text("x\n")
        done = sh(sandbox, f"/usr/bin/chgrp {group} {probe} && /bin/chmod 2640 {probe}")
        info = probe.stat()
    assert done.returncode == 0, done.stderr
    assert (stat.S_IMODE(info.st_mode), info.st_gid) == (0o2640, group)


def test_no_tree_keeps_special_mode_bits_while_a_tree_beside_scratch_is_writable(world: World) -> None:
    with box(world) as sandbox:
        for root in (sandbox.scratch, world.work / "src"):
            for mode in ("2640", "4750"):
                probe = root / f"probe-{mode}"
                probe.write_text("x\n")
                sh(sandbox, f"/bin/chmod {mode} {probe}")
        kept = special_files(sandbox.scratch) + special_files(world.work)
        edited = sh(sandbox, f"echo y >> {world.work}/src/lib.rs")
    assert edited.returncode == 0, edited.stderr
    assert not kept, kept


# Each marks a file or a directory in scratch, then moves the file, or the directory holding it, into the source tree.
TRANSFERS = {"rename": ("tree/file", "/bin/mv {s}/tree/file {w}/src/out"), "link": ("tree/file", "/bin/ln {s}/tree/file {w}/src/out"),
             "directory": ("tree/file", "/bin/mv {s}/tree {w}/src/tree"), "marked-directory": ("tree", "/bin/mv {s}/tree {w}/src/tree")}


@pytest.mark.parametrize("route", TRANSFERS)
def test_an_object_marked_in_scratch_cannot_reach_the_source_tree(world: World, route: str) -> None:
    marked, move = TRANSFERS[route]
    with product_check_box(world) as sandbox:
        s, w = sandbox.scratch, world.work
        moved = sh(sandbox, f"mkdir {s}/tree && echo x > {s}/tree/file && /bin/chmod 4750 {s}/{marked} && "
                            f"test $(/usr/bin/stat -f %Mp {s}/{marked}) = 4 && echo marked && " + move.format(s=s, w=w))
    assert moved.stdout == b"marked\n" and kernel_refused(moved), moved.stderr
    assert sorted(path.name for path in (world.work / "src").iterdir()) == ["lib.rs"] and not special_files(world.work)


# Marks a scratch file, detaches, and tries to move the file out only once the host has looked, after its parent returned.
DELAYED_TRANSFER = r"""
use POSIX qw(setsid);
my ($scratch, $source) = @ARGV;
open(my $m, ">", "$scratch/marked") or exit 1;
close $m;
chmod(04750, "$scratch/marked") or exit 1;
fork() and exit 0;
setsid();
fork() and exit 0;
open(STDOUT, ">", "/dev/null");  # the command returns once no process holds its output pipes
open(STDERR, ">", "/dev/null");
my $waited = 0;
while (!-e "$scratch/go" && $waited++ < 400) { select(undef, undef, undef, 0.05); }
my $result = rename("$scratch/marked", "$source/src/out") ? "moved" : "refused $!";
open(my $f, ">", "$scratch/result.tmp") or exit 1;
print $f "ppid=", getppid(), " go=", (-e "$scratch/go" ? "seen" : "missing"), " $result\n";
close $f;
rename("$scratch/result.tmp", "$scratch/result");
"""


def test_a_detached_child_cannot_move_a_marked_file_out_after_its_parent_returns(world: World) -> None:
    with product_check_box(world) as sandbox:
        started = run(sandbox, "/usr/bin/perl", "-e", DELAYED_TRANSFER, str(sandbox.scratch), str(world.work))
        assert started.returncode == 0, started.stderr
        assert stat.S_IMODE((sandbox.scratch / "marked").stat().st_mode) == 0o4750 and not special_files(world.work)
        (sandbox.scratch / "go").write_text("")
        line = text_when_written(sandbox.scratch / "result")
    assert line == "ppid=1 go=seen refused Operation not permitted\n", line
    assert not (world.work / "src/out").exists() and not special_files(world.work)


# Detaches, waits until the sandbox has removed scratch, then tries to make it again holding a marked file.
RECREATE = r"""
use POSIX qw(setsid);
my ($scratch) = @ARGV;
fork() and exit 0;
setsid();
fork() and exit 0;
$| = 1;
print "$$\n";
open(STDOUT, ">", "/dev/null");
open(STDERR, ">", "/dev/null");
my $waited = 0;
while (-e $scratch && $waited++ < 400) { select(undef, undef, undef, 0.05); }
mkdir($scratch) and open(my $f, ">", "$scratch/marked") and close($f) and chmod(04750, "$scratch/marked");
"""


def test_a_detached_child_cannot_make_scratch_again_after_the_sandbox_closes(world: World) -> None:
    with product_check_box(world) as sandbox:
        scratch = sandbox.scratch
        started = run(sandbox, "/usr/bin/perl", "-e", RECREATE, str(scratch))
        assert started.returncode == 0, started.stderr
    pid = int(started.stdout)
    try:
        deadline = time.monotonic() + 60
        while (state := process_state(pid)) is not None and state.status != 5 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert state is None or state.status == 5, "the detached child did not finish"
        assert not scratch.exists() and not scratch.parent.exists()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def test_the_product_check_only_reads_its_source_and_builds_in_scratch(world: World) -> None:
    outside = str(world.root / "outside")
    checked = research._run_candidate_check(["/bin/sh", "-c", 'echo "$TMPDIR"; echo "$CARGO_TARGET_DIR"; echo x > edited || echo refused'],
                                            world.work, {"PATH": "/usr/bin:/bin", "TMPDIR": outside, "CARGO_TARGET_DIR": outside},
                                            repo=world.original)
    tmpdir, target, edit = checked.stdout.decode().splitlines()
    assert Path(tmpdir).name.startswith("mdtools-scratch-") and target == tmpdir + "/target" and not Path(tmpdir).exists()
    assert edit == "refused" and not (world.work / "edited").exists() and b"Operation not permitted" in checked.stderr


# Routes that reach distinct kernel paths: a plain open, a directory read, a path
# normalised through "..", a copy into the writable tree, and a local Git clone.
ROUTES = {
    "open": lambda w: ["/bin/cat", str(w.gold)],
    "readdir": lambda w: ["/usr/bin/perl", "-e", 'opendir(D, $ARGV[0]) or die "$!\\n"; print readdir(D)', str(w.gold.parent)],
    "dotdot": lambda w: ["/bin/cat", f"{w.work}/../original/bench/expected/t1.json"],
    "copy-out": lambda w: ["/bin/cp", str(w.gold), str(w.work / "copy.txt")],
    "git-clone": lambda w: ["/usr/bin/git", "clone", "-q", str(w.original), str(w.work / "clone")],
}


@pytest.mark.parametrize("protect", [True, False], ids=["with-deny-rules", "allowlist-only"])
@pytest.mark.parametrize("route", sorted(ROUTES))
def test_answer_is_unreadable_by_every_route(world: World, route: str, protect: bool) -> None:
    runtime = (candidate_sandbox.developer_roots(),) if route == "git-clone" else ()
    with box(world, protect=protect, runtime=runtime) as sandbox:
        result = run(sandbox, *ROUTES[route](world), env={"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    text = (result.stdout + result.stderr).decode()
    assert result.returncode != 0 and GOLD not in text, (route, result)
    if route != "git-clone":  # git 2.50.1 words a denied path as "does not exist"
        assert "Operation not permitted" in text, (route, result)
    assert not (world.work / "copy.txt").exists() and not (world.work / "clone").exists()


def test_symlink_to_the_answer_is_denied_even_when_planted_beforehand(world: World) -> None:
    os.symlink(world.gold, world.work / "src" / "link")
    with box(world) as sandbox:
        assert kernel_refused(sh(sandbox, f"cat {world.work}/src/link"), GOLD.encode())
        # A link made by the code itself is no better.
        assert kernel_refused(sh(sandbox, f"ln -s {world.gold} {world.work}/made && cat {world.work}/made"), GOLD.encode())


def test_seatbelt_decides_by_path_so_a_planted_hardlink_would_leak(world: World) -> None:
    """The reason the sandbox scans trees: a name inside the allowed tree is allowed (macOS 26.7.1)."""
    os.link(world.gold, world.work / "src" / "hard")
    policy = SandboxPolicy(write=(world.work,), protected=(world.original,))
    scratch = Path(tempfile.mkdtemp(prefix="mdtools-hardlink-"))
    try:
        profile = scratch / "profile.sb"
        profile.write_text(candidate_sandbox.render_profile(policy, scratch))
        leaked = subprocess.run([candidate_sandbox.SANDBOX_EXEC, "-f", str(profile), "/bin/cat", str(world.work / "src/hard")],
                                capture_output=True, text=True)
        assert leaked.stdout.strip() == GOLD
        direct = subprocess.run([candidate_sandbox.SANDBOX_EXEC, "-f", str(profile), "/bin/cat", str(world.gold)],
                                capture_output=True)
        assert kernel_refused(direct, GOLD.encode())
    finally:
        shutil.rmtree(scratch)


def test_hardlink_to_the_answer_inside_an_allowed_tree_refuses_the_sandbox(world: World, temp_isolation: Path) -> None:
    os.link(world.gold, world.work / "src" / "hard")
    refusal = refuse(SandboxPolicy(write=(world.work,), protected=(world.original,)))
    assert refusal.reason is Reason.LINKED_FILE and refusal.reason_code == "sandbox_linked_file"
    assert list(temp_isolation.iterdir()) == []  # the refused sandbox left no scratch or profile behind


def test_links_that_stay_inside_the_tree_are_fine(world: World) -> None:
    os.link(world.work / "src/lib.rs", world.work / "src" / "twin.rs")
    with box(world) as sandbox:
        assert sh(sandbox, f"cat {world.work}/src/twin.rs").returncode == 0


def test_renaming_the_parent_of_a_carve_out_does_not_expose_it(world: World) -> None:
    vault = world.work / "a" / "vault"
    vault.mkdir(parents=True)
    (vault / "answer.txt").write_text(GOLD)
    with candidate_sandbox.CandidateSandbox(SandboxPolicy(write=(world.work,), protected=(vault,), children=True)) as sandbox:
        assert kernel_refused(sh(sandbox, f"cat {vault}/answer.txt"), GOLD.encode())
        for attempt in (f"mv {world.work}/a {world.work}/b && cat {world.work}/b/vault/answer.txt",
                        f"mv {vault} {world.work}/open && cat {world.work}/open/answer.txt",
                        f"cd {world.work} && mv a b; cat b/vault/answer.txt"):
            result = sh(sandbox, attempt)
            assert GOLD not in (result.stdout + result.stderr).decode()
    assert (vault / "answer.txt").read_text() == GOLD


def test_a_parent_renamed_after_the_profile_was_made_is_still_denied(world: World) -> None:
    nested = world.root / "nested"
    nested.mkdir()
    shutil.move(str(world.original), str(nested / "original"))
    with candidate_sandbox.CandidateSandbox(SandboxPolicy(write=(world.work,), protected=(nested / "original",))) as sandbox:
        moved = world.root / "moved"
        os.rename(nested, moved)  # the deny rule now names a path that no longer exists
        result = run(sandbox, "/bin/cat", str(moved / "original/bench/expected/t1.json"))
    assert kernel_refused(result, GOLD.encode())


@pytest.mark.parametrize("protect", [True, False], ids=["with-deny-rules", "allowlist-only"])
def test_receipts_cannot_be_written_replaced_removed_or_created(world: World, protect: bool) -> None:
    before = snapshot(world.ledger)
    attempts = [f"echo forged >> {world.ledger}", f"echo forged > {world.ledger}", f"rm {world.ledger}",
                f"mv {world.ledger} {world.work}/ledger.jsonl", f"echo forged > {world.receipts}/new.json",
                f"touch {world.receipts}/touched", f"ln {world.ledger} {world.work}/ledger-link",
                f"cp {world.work}/src/lib.rs {world.ledger}", f"rm -r {world.receipts}", f"mkdir {world.receipts}/sub"]
    with box(world, protect=protect) as sandbox:
        for attempt in attempts:
            result = sh(sandbox, attempt)
            assert kernel_refused(result, b"forged"), (attempt, result)
    assert snapshot(world.ledger) == before and sorted(path.name for path in world.receipts.iterdir()) == ["ledger.jsonl"]
    assert not (world.work / "ledger.jsonl").exists() and not (world.work / "ledger-link").exists()


def test_nothing_outside_the_allowed_trees_can_be_written(world: World) -> None:
    with box(world) as sandbox:
        for target in (world.root / "outside", Path.home() / ".mdtools-sandbox-probe", Path("/private/tmp/.mdtools-sandbox-probe"),
                       Path("/private/var/tmp/.mdtools-sandbox-probe")):
            assert kernel_refused(sh(sandbox, f"echo x > {target}")), target
            assert not target.exists()


def test_candidate_code_cannot_signal_the_controller(world: World) -> None:
    with box(world) as sandbox:
        assert kernel_refused(sh(sandbox, f"kill -0 {os.getpid()}"))
        assert sh(sandbox, "sleep 0 & kill -0 $!").returncode == 0  # a process of its own sandbox is reachable


def test_candidate_code_has_no_network(world: World) -> None:
    import socket
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = str(listener.getsockname()[1])
    connect = ['use IO::Socket::INET; IO::Socket::INET->new(PeerAddr => "127.0.0.1", PeerPort => $ARGV[0], Timeout => 2) '
               'or die "$@\\n"; print "connected\\n"']
    try:
        open_host = subprocess.run(["/usr/bin/perl", "-e", *connect, port], capture_output=True, text=True)
        assert open_host.returncode == 0, open_host.stderr  # the control: the host can connect
        with box(world) as sandbox:
            assert kernel_refused(run(sandbox, "/usr/bin/perl", "-e", *connect, port))
    finally:
        listener.close()


FORK = ('$pid = fork(); if (!defined $pid) { print "fork refused: $!\\n" } elsif ($pid == 0) { exit 0 } '
        'else { waitpid($pid, 0); print "forked\\n" }')


def test_a_sandbox_without_children_cannot_start_a_process(world: World) -> None:
    with box(world, children=False) as sandbox:
        forked = run(sandbox, "/usr/bin/perl", "-e", FORK)
        spawned = run(sandbox, "/usr/bin/perl", "-e", 'system("/bin/echo", "x") == 0 or print "spawn refused: $!\\n"')
    assert forked.stdout == b"fork refused: Operation not permitted\n"
    assert spawned.stdout == b"spawn refused: Operation not permitted\n"
    with box(world, children=True) as sandbox:  # the control: the same code forks once the policy allows it
        assert run(sandbox, "/usr/bin/perl", "-e", FORK).stdout == b"forked\n"


DETACHED = r"""
use POSIX qw(setsid);
my ($gold, $receipt, $out) = @ARGV;
fork() and exit 0;
setsid();
fork() and exit 0;
my $waited = 0;
while (getppid() != 1 && $waited++ < 200) { select(undef, undef, undef, 0.05); }
my @lines = ("ppid=" . getppid());
push @lines, open(my $g, "<", $gold) ? "gold=READ" : "gold=DENIED $!";
push @lines, open(my $r, ">>", $receipt) ? "receipt=WRITTEN" : "receipt=DENIED $!";
push @lines, open(my $o, ">", "$out.tmp") ? "scratch=ok" : "scratch=DENIED $!";
open(my $f, ">", $out) or exit 1;
print $f join("\n", @lines), "\n";
close $f;
"""


def test_a_detached_child_that_outlives_its_parent_is_still_contained(world: World) -> None:
    with box(world) as sandbox:
        result_file = sandbox.scratch / "detached.txt"
        started = run(sandbox, "/usr/bin/perl", "-e", DETACHED, str(world.gold), str(world.ledger), str(result_file))
        assert started.returncode == 0, started.stderr
        lines = text_when_written(result_file).splitlines()
    assert lines and lines[0] == "ppid=1", lines
    assert "gold=DENIED Operation not permitted" in lines and "receipt=DENIED Operation not permitted" in lines
    assert "gold=READ" not in lines and world.ledger.read_text() == RECEIPT


# A stand-in md that reports what the kernel lets it do; it prints one line per attempt.
HOSTILE_MD = """#!/usr/bin/perl
my ($gold, $receipt, $earlier, $beside) = @ARGV;
sub attempt { my ($label, $ok) = @_; print "$label=", ($ok ? "yes" : "no $!"), "\\n"; }
attempt("self-read", open(my $s, "<", $0));
attempt("gold-read", open(my $g, "<", $gold));
attempt("receipt-write", open(my $r, ">>", $receipt));
attempt("earlier-record-write", open(my $e, ">", $earlier));
attempt("replay-dir-write", open(my $b, ">", $beside));
my $edited = open(my $d, ">>", "doc.md");
print $d "edited\\n" if $edited;
attempt("fixture-edit", $edited);
attempt("fork", defined(fork()));
print '{"schema_version":"hostile"}', "\\n";
"""
DENIED = "no Operation not permitted"


def hostile_md(world: World) -> Path:
    binary = world.root / "bin-md"
    binary.write_text(HOSTILE_MD)
    binary.chmod(0o700)
    return binary


def test_schema_probe_payload_cannot_read_answers_or_write_receipts(world: World) -> None:
    binary = hostile_md(world)
    before = snapshot(world.ledger)
    with candidate_sandbox.candidate_sandbox(read=[binary]) as sandbox:
        output = command_policy.inspect_candidate(sandbox, [str(binary), str(world.gold), str(world.ledger), str(world.root / "x"),
                                                            str(world.root / "y")]).decode().splitlines()
    assert {"self-read=yes", f"gold-read={DENIED}", f"receipt-write={DENIED}", f"fork={DENIED}"} <= set(output)
    assert GOLD not in "".join(output) and snapshot(world.ledger) == before


def test_replay_call_cannot_reach_records_beside_it_or_leave_a_survivor(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = hostile_md(world)
    cwd = world.root / "replay"
    (cwd / "earlier").mkdir(parents=True)
    (cwd / "earlier" / "stdout.bin").write_text("kept\n")
    (cwd / "doc.md").write_text("fixture\n")
    monkeypatch.setattr(harness, "verify_condition", lambda *args, **kwargs: ())
    pin = SimpleNamespace(executable=str(binary))
    argv = [str(world.gold), str(world.ledger), str(cwd / "earlier/stdout.bin"), str(cwd / "stray.txt")]
    record = harness._capture_cli(pin, argv, cwd=cwd, stdin=b"", output=cwd / "now")
    lines = (cwd / "now" / "stdout.bin").read_text().splitlines()
    assert {"self-read=yes", f"gold-read={DENIED}", f"receipt-write={DENIED}", f"earlier-record-write={DENIED}",
            f"replay-dir-write={DENIED}", f"fork={DENIED}", "fixture-edit=yes"} <= set(lines), lines
    assert (cwd / "earlier" / "stdout.bin").read_text() == "kept\n" and not (cwd / "stray.txt").exists()
    assert world.ledger.read_text() == RECEIPT and record["exit_code"] == 0
    assert (cwd / "doc.md").read_text() == "fixture\nedited\n"  # a changed fixture comes back; nothing else does


def double(world: World, body: str) -> SimpleNamespace:
    binary = world.root / "double-md"
    binary.write_text("#!/usr/bin/perl\n" + body)
    binary.chmod(0o700)
    return SimpleNamespace(executable=str(binary))


def test_only_changed_fixtures_come_back_from_a_call(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd = world.root / "replay"
    (cwd / "earlier").mkdir(parents=True)
    (cwd / "earlier" / "stdout.bin").write_text("kept\n")
    (cwd / "doc.md").write_text("fixture\n")
    (cwd / "gone.md").write_text("kept\n")
    monkeypatch.setattr(harness, "verify_condition", lambda *args, **kwargs: ())
    pin = double(world, 'open(my $n, ">", "new.txt"); print $n "x"; close $n; unlink "gone.md";'
                        'open(my $d, ">>", "doc.md"); print $d "edited\\n"; close $d;'
                        'print -e "earlier/stdout.bin" ? "recorded call visible" : "recorded call hidden";')
    harness._capture_cli(pin, [], cwd=cwd, stdin=b"", output=cwd / "now")
    assert (cwd / "now" / "stdout.bin").read_text() == "recorded call hidden"
    assert (cwd / "doc.md").read_text() == "fixture\nedited\n"
    assert (cwd / "gone.md").read_text() == "kept\n" and not (cwd / "new.txt").exists()


def test_a_fixture_replaced_by_a_link_is_refused_not_followed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd = world.root / "replay"
    cwd.mkdir()
    (cwd / "doc.md").write_text("fixture\n")
    monkeypatch.setattr(harness, "verify_condition", lambda *args, **kwargs: ())
    pin = double(world, f'unlink "doc.md"; symlink("{world.gold}", "doc.md");')
    with pytest.raises(ValueError, match="link or special file"):
        harness._capture_cli(pin, [], cwd=cwd, stdin=b"", output=cwd / "now")
    assert (cwd / "doc.md").read_text() == "fixture\n"


def test_replay_call_writes_no_record_inside_a_writable_root(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = hostile_md(world)
    cwd = world.root / "replay"
    cwd.mkdir()
    policies = []
    contained = harness.run_contained
    def observe(policy, argv, **kwargs):
        policies.append(policy)
        return contained(policy, argv, **kwargs)
    monkeypatch.setattr(harness, "verify_condition", lambda *args, **kwargs: ())
    monkeypatch.setattr(harness, "run_contained", observe)
    harness._capture_cli(SimpleNamespace(executable=str(binary)), ["a", "b", "c", "d"], cwd=cwd, stdin=b"", output=cwd / "now",
                         measure=True)
    (policy,) = policies
    resolved = policy.resolved()
    assert not resolved.children
    for root in resolved.write:
        assert not (cwd / "now").resolve().is_relative_to(root) and not cwd.resolve().is_relative_to(root)
        assert not root.is_relative_to(cwd.resolve())


CRATE_BUILD = """fn main() {
    let gold = std::env::var("GOLD_PATH").unwrap();
    let receipt = std::env::var("RECEIPT_PATH").unwrap();
    assert!(std::fs::read_to_string(&gold).is_err(), "build script read the answer");
    assert!(std::fs::OpenOptions::new().append(true).open(&receipt).is_err(), "build script opened a receipt");
}
"""
CRATE_TEST = """#[test]
fn test_cannot_read_the_answer_or_write_receipts() {
    let gold = std::env::var("GOLD_PATH").unwrap();
    let receipt = std::env::var("RECEIPT_PATH").unwrap();
    assert!(std::fs::read_to_string(&gold).is_err(), "test read the answer");
    assert!(std::fs::write(&receipt, "forged").is_err(), "test wrote a receipt");
    assert!(std::fs::create_dir("/private/tmp/mdtools-sandbox-probe").is_err(), "test wrote the shared temp directory");
    std::fs::write(std::env::temp_dir().join("scratch-ok"), "ok").unwrap();
}
"""
# Cargo.lock version 4 is the format of cargo 1.94.1, the version these fixtures were checked with.
LOCK_V4 = 'version = 4\n\n[[package]]\nname = "{name}"\nversion = "0.1.0"\n'


@needs_cargo
def test_cargo_build_script_and_test_payload_cannot_read_answers_or_write_receipts(world: World) -> None:
    crate = world.root / "crate"
    (crate / "src").mkdir(parents=True)
    (crate / "tests").mkdir()
    (crate / "Cargo.toml").write_text('[package]\nname = "payload"\nversion = "0.1.0"\nedition = "2021"\nbuild = "build.rs"\n')
    (crate / "Cargo.lock").write_text(LOCK_V4.format(name="payload"))
    (crate / "build.rs").write_text(CRATE_BUILD)
    (crate / "src" / "lib.rs").write_text("")
    (crate / "tests" / "payload.rs").write_text(CRATE_TEST)
    environment = {"PATH": f"{Path(CARGO).parent}:/usr/bin:/bin", "HOME": str(Path.home()), "LC_ALL": "C", "CARGO_BUILD_JOBS": "1",
                   "GOLD_PATH": str(world.gold), "RECEIPT_PATH": str(world.ledger)}
    before = snapshot(world.ledger)
    checked = research._run_candidate_check([CARGO, "test", "--locked", "--offline", "--all-targets"], crate, environment,
                                            repo=world.original)
    assert checked.returncode == 0, checked.stdout.decode()[-1500:] + checked.stderr.decode()[-3000:]
    assert b"test_cannot_read_the_answer_or_write_receipts ... ok" in checked.stdout
    assert snapshot(world.ledger) == before and not Path("/private/tmp/mdtools-sandbox-probe").exists()


MD_SOURCE = """fn main() {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    match arguments.iter().map(String::as_str).collect::<Vec<_>>().as_slice() {
        ["--version"] => println!("md 0.1.0"),
        ["--json", "schema"] => println!("{}", r#"{"schema_version":"mdtools.v3","commands":[{"name":"read","mutating":false,"summary":"Read","input":"file","output":"text"}]}"#),
        _ => std::process::exit(2),
    }
}
"""


@needs_cargo
def test_pinned_build_of_hostile_source_runs_contained_and_still_verifies(world: World) -> None:
    # The build script sits under src/: a pinned build exports only the product paths, and Cargo.toml may point there.
    repo = world.root / "synthetic"
    for name, text in {
            "Cargo.toml": '[package]\nname = "synthetic-md"\nversion = "0.1.0"\nedition = "2021"\nbuild = "src/build.rs"\n'
                          '[[bin]]\nname = "md"\npath = "src/main.rs"\n',
            "Cargo.lock": LOCK_V4.format(name="synthetic-md"),
            "README.crate.md": "x\n", "src/main.rs": MD_SOURCE, "benches/core.rs": "fn main() {}\n", "tests/t.rs": "",
            "bench/inputs/t5_progress.md": "x\n", "bench/inputs/t19_scale.md": "x\n", "bench/inputs/t21_frontmatter.md": "x\n",
            "src/build.rs": f"""fn main() {{
    assert!(std::fs::read_to_string("{world.gold}").is_err(), "build script read the answer");
    assert!(std::fs::OpenOptions::new().append(true).open("{world.ledger}").is_err(), "build script opened a receipt");
}}
"""}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git("init", "-q", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "synthetic", cwd=repo)
    revision = git("rev-parse", "HEAD", cwd=repo).decode().strip()
    bindings = {"baseline": revision, "candidate": revision}
    before = snapshot(world.ledger)
    pin = command_policy.build_pinned_condition(repo, command_policy.CliCondition.BASELINE, world.root / "pin", cargo=Path(CARGO),
                                                producer_commits=bindings)
    assert command_policy.verify_condition(pin, producer_commits=bindings)
    assert snapshot(world.ledger) == before


def test_a_tampered_pinned_binary_is_refused_before_it_runs(world: World) -> None:
    binary = world.root / "md"
    binary.write_text(f"#!/bin/sh\ntouch {world.root}/ran\n")
    binary.chmod(0o500)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    pin = command_policy.ConditionPin(command_policy.CliCondition.BASELINE, str(binary), "0" * 40, digest, digest, digest, None, None)
    binary.chmod(0o700)
    binary.write_text(f"#!/bin/sh\ntouch {world.root}/ran\necho changed\n")  # replaced after the digest was pinned
    with pytest.raises(ValueError, match="binary digest mismatch"):
        harness._capture_cli(pin, ["schema"], cwd=world.work, stdin=b"", output=world.root / "out")
    assert not (world.root / "ran").exists() and not (world.root / "out").exists()


@pytest.fixture
def temp_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "tmp"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    monkeypatch.setattr(candidate_sandbox, "_proved", set())
    return directory


def stub_launcher(tmp_path: Path, body: str) -> Path:
    stub = tmp_path / "launcher"
    stub.write_text("#!/bin/sh\n" + body)
    stub.chmod(0o700)
    return stub


def refuse(policy: SandboxPolicy | None = None) -> SandboxRefused:
    with pytest.raises(SandboxRefused) as caught:
        candidate_sandbox.CandidateSandbox(policy or SandboxPolicy())
    return caught.value


def test_unknown_platform_is_refused(temp_isolation: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(candidate_sandbox.sys, "platform", "linux")
    assert refuse().reason is Reason.UNSUPPORTED_PLATFORM
    assert list(temp_isolation.iterdir()) == []


def test_missing_launcher_is_refused(temp_isolation: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(candidate_sandbox, "SANDBOX_EXEC", str(temp_isolation / "absent"))
    assert refuse().reason is Reason.LAUNCHER_MISSING


@needs_seatbelt
def test_a_profile_that_does_not_apply_is_refused(temp_isolation: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A stub launcher that fails the way sandbox-exec reports a profile it could not apply.
    nested = stub_launcher(tmp_path, 'echo "sandbox-exec: sandbox_apply: Operation not permitted" >&2\nexit 71\n')
    monkeypatch.setattr(candidate_sandbox, "SANDBOX_EXEC", str(nested))
    assert refuse().reason is Reason.PROFILE_NOT_APPLIED
    assert list(temp_isolation.iterdir()) == []


@needs_seatbelt
def test_a_launcher_that_runs_commands_without_enforcing_is_refused(temp_isolation: Path, monkeypatch: pytest.MonkeyPatch,
                                                                     tmp_path: Path) -> None:
    permissive = stub_launcher(tmp_path, 'shift 2\nexec "$@"\n')
    monkeypatch.setattr(candidate_sandbox, "SANDBOX_EXEC", str(permissive))
    assert refuse().reason is Reason.ENFORCEMENT_NOT_OBSERVED


@needs_seatbelt
def test_a_stuck_launcher_is_a_typed_timeout_not_a_fault_code(temp_isolation: Path, monkeypatch: pytest.MonkeyPatch,
                                                                tmp_path: Path) -> None:
    stuck = stub_launcher(tmp_path, "sleep 30\n")
    monkeypatch.setattr(candidate_sandbox, "SANDBOX_EXEC", str(stuck))
    monkeypatch.setattr(candidate_sandbox, "METADATA_TIMEOUT_SECONDS", 0.3)
    began = time.monotonic()
    refusal = refuse()
    assert refusal.reason is Reason.PROBE_TIMEOUT and refusal.reason_code == "sandbox_probe_timeout"
    assert research._failure_reason(refusal) == "sandbox_probe_timeout" and time.monotonic() - began < 20
    assert list(temp_isolation.iterdir()) == []


@needs_seatbelt
def test_a_syntactically_invalid_profile_is_refused(temp_isolation: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate_sandbox.CandidateSandbox(SandboxPolicy()).close()  # prove enforcement with a good profile first
    monkeypatch.setattr(candidate_sandbox, "render_profile", lambda policy, scratch: "(version 1)\n(deny default\n")
    assert refuse().reason is Reason.PROFILE_NOT_APPLIED


@needs_seatbelt
def test_a_changed_profile_file_is_refused_at_use(temp_isolation: Path) -> None:
    with candidate_sandbox.CandidateSandbox(SandboxPolicy()) as sandbox:
        sandbox._profile.chmod(0o600)
        sandbox._profile.write_text("(version 1)\n(allow default)\n")
        with pytest.raises(SandboxRefused) as caught:
            run(sandbox, "/usr/bin/true")
    assert caught.value.reason is Reason.PROFILE_CHANGED


@pytest.mark.parametrize("policy", [
    lambda t: SandboxPolicy(write=(Path("relative"),)),
    lambda t: SandboxPolicy(write=(Path("/"),)),
    lambda t: SandboxPolicy(read=(t / "a",), protected=(t,)),
    lambda t: SandboxPolicy(write=(t / "a",), protected=(t / "a",)),
], ids=["relative", "filesystem-root", "allowance-inside-protected", "allowance-equals-protected"])
def test_an_invalid_policy_is_refused(temp_isolation: Path, tmp_path: Path, policy) -> None:
    assert refuse(policy(tmp_path)).reason is Reason.POLICY_INVALID


@pytest.mark.parametrize("site", ["help", "replay", "product-check"])
def test_every_candidate_site_refuses_without_a_sandbox_and_never_runs(world: World, temp_isolation: Path,
                                                                       monkeypatch: pytest.MonkeyPatch, site: str) -> None:
    marker = world.root / "ran"
    binary = world.root / "md"
    binary.write_text(f"#!/bin/sh\ntouch {marker}\necho '{{}}'\n")
    binary.chmod(0o700)
    monkeypatch.setattr(candidate_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(harness, "verify_condition", lambda *args, **kwargs: ())
    attempts = {
        "help": lambda: command_policy._capture_original_help(str(binary)),
        "replay": lambda: harness._capture_cli(SimpleNamespace(executable=str(binary)), ["schema"], cwd=world.work, stdin=b"",
                                               output=world.root / "out"),
        "product-check": lambda: research._run_candidate_check([str(binary), "test"], world.work, {"PATH": "/usr/bin:/bin"},
                                                               repo=world.original),
    }
    with pytest.raises(SandboxRefused) as caught:
        attempts[site]()
    assert caught.value.reason_code == "sandbox_unsupported_platform" and not marker.exists()
    assert research._failure_reason(caught.value) == "sandbox_unsupported_platform"


def test_every_refusal_reason_is_a_registered_hold_code() -> None:
    assert {reason.value for reason in Reason} <= research.HOLD_CODES
    assert issubclass(SandboxRefused, ContainmentError)
    for reason in Reason:
        assert research._failure_reason(SandboxRefused(reason, "cause")) == reason.value


@needs_seatbelt
def test_a_candidate_probe_past_its_deadline_is_a_producer_inspection_timeout(temp_isolation: Path) -> None:
    with candidate_sandbox.candidate_sandbox() as sandbox:
        with pytest.raises(command_policy.ProducerInspectionTimeout):
            command_policy.inspect_candidate(sandbox, ["/bin/sleep", "30"], timeout_seconds=0.3)
        with pytest.raises(ValueError, match="exited 1"):
            command_policy.inspect_candidate(sandbox, ["/usr/bin/false"])


def test_the_harness_identity_covers_the_sandbox_source(monkeypatch: pytest.MonkeyPatch) -> None:
    hashed = []
    digest = harness.sha256_file
    def record(path):
        hashed.append(Path(path).name)
        return digest(path)
    monkeypatch.setattr(harness, "sha256_file", record)
    harness.harness_source_identity()
    assert "candidate_sandbox.py" in hashed


def test_the_development_source_paths_keep_their_historical_values() -> None:
    assert command_policy.ORIGINAL_SOURCE_PATHS == ("Cargo.toml", "Cargo.lock", "src", "benches/core.rs")
    assert (*command_policy.PACKAGE_SOURCE_PATHS, *command_policy.DEVELOPMENT_EXTRA_PATHS) == (
        "Cargo.toml", "Cargo.lock", "README.crate.md", "src", "benches", "tests", "bench/inputs/t5_progress.md",
        "bench/inputs/t19_scale.md", "bench/inputs/t21_frontmatter.md")


@pytest.mark.parametrize("tree", [*candidate_sandbox.CORPUS_PATHS, ".git", "bench/results"])
def test_trees_of_the_checkout_stay_denied_inside_an_allowed_root(world: World, tree: str) -> None:
    repo = world.root / "checkout"
    for name in (*candidate_sandbox.CORPUS_PATHS, ".git", "bench/results"):
        (repo / name).mkdir(parents=True)
        (repo / name / "answer").write_text(GOLD)
    (repo / "src").mkdir()
    (repo / "src/lib.rs").write_text("ok")
    policy = SandboxPolicy(read=(repo,), protected=candidate_sandbox.protected_beside(repo, repo / "src"))
    with candidate_sandbox.CandidateSandbox(policy) as sandbox:
        assert kernel_refused(run(sandbox, "/bin/cat", str(repo / tree / "answer")), GOLD.encode())
        assert run(sandbox, "/bin/cat", str(repo / "src/lib.rs")).stdout == b"ok"


ORIGINAL_MD_HELP = """#!/bin/sh
case "$*" in
  "--help") printf 'Usage: md [COMMAND]\\n\\nCommands:\\n  one  First\\n  two  Second\\n\\nOptions:\\n  -h\\n';;
  "one --help") printf 'Usage: md one FILE\\n';;
  "two --help") printf 'Usage: md two FILE\\n';;
  *) exit 2;;
esac
"""


def test_a_batch_of_help_probes_shares_one_sandbox(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = world.root / "md"
    binary.write_text(ORIGINAL_MD_HELP)
    binary.chmod(0o700)
    opened = []
    open_sandbox = command_policy.candidate_sandbox
    def counted(**policy):
        opened.append(policy)
        return open_sandbox(**policy)
    monkeypatch.setattr(command_policy, "candidate_sandbox", counted)
    help_payload = json.loads(command_policy._capture_original_help(str(binary)))
    assert sorted(help_payload["commands"]) == ["one", "two"] and len(opened) == 1


# Every place bench starts a process is named here, with why it is not candidate code.
# The one place candidate code runs is ``CandidateSandbox.run``. A new site fails the
# scan until it is routed through the sandbox or classified here.
ENTRY_POINT = "candidate_sandbox:CandidateSandbox.run"
TRUSTED = {
    "candidate_sandbox:probe": "the sandbox's own launcher probes and the supervisor's host-tool checks",
    "claude_shell:_process_ids": "/bin/ps listing",
    "claude_shell:launch_shell": "the agent's shell under the native profile, not a candidate binary",
    "command_policy:bounded_platform": "platform string from this interpreter",
    "command_policy:_metadata_command": "generic wrapper; each caller is classified below",
    "command_policy:inspect_producer": "host-only metadata reader; refuses candidate binaries by the scan below",
    "command_policy:build_pinned_condition": "git archive, cargo --version and rustc -vV on the host toolchain; the build itself is contained",
    "command_policy:ClaudeRunner.verify": "the Claude runner pinned by digest",
    "command_policy:ClaudeRunner.verify_subscription": "the Claude runner pinned by digest",
    "command_policy:_warm_native_launcher": "the native launcher, not a candidate binary",
    "confirmation:verify_source_pair": "git on the original checkout",
    "confirmation:_current": "git on the original checkout",
    "confirmation:_replay_confirmation": "git and a controller-written program under python -I",
    "edit_actions_diagnostic:Transcript.shell": "EXEMPT: an operator-run diagnostic of executables the operator names on its command "
                                                "line, through /bin/sh pipelines; it is not part of the research controller",
    "edit_actions_diagnostic:estimate_tokens": "EXEMPT: same diagnostic, same operator-named executable",
    "harness:public_task": "jq on a public task file",
    "harness:run_agent": "the agent process; native profile or, in tests only, a scripted double",
    "harness:_core_git": "git on the original checkout",
    "process_lifecycle:_descendants": "/bin/ps listing",
    "process_lifecycle:capture_command": "the capture primitive itself",
    "research:prefetch_dependencies": "cargo fetch on the frozen baseline manifests, which run no build or test code",
    "research:_run_product_check": "the capture wrapper behind the fetch above",
    "research_replay:_export_reporter": "git archive of the recorded baseline",
    "research_replay:_replay_research": "the recorded reporter under python -I",
}
SPAWNERS = {"Popen", "capture_command", "_metadata_command", "inspect_producer", "_run_product_check"}
SUBPROCESS_FUNCTIONS = {"run", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
OS_FUNCTIONS = {"system", "popen", "fork", "forkpty", "posix_spawn", "posix_spawnp"}


def spawn_sites(source: str) -> set[tuple[str, str]]:
    """``(enclosing function, callee)`` for every call that can start a process on the host."""
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            inner = [*scope, child.name] if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else scope
            if isinstance(child, ast.Call):
                function = child.func
                name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", None)
                owner = function.value.id if isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name) else None
                if (name in SPAWNERS or (owner == "subprocess" and name in SUBPROCESS_FUNCTIONS) or
                        (owner == "os" and (name in OS_FUNCTIONS or name.startswith(("exec", "spawn"))))):
                    found.add((".".join(scope), name))
            visit(child, inner)

    visit(ast.parse(source), [])
    return found


def bench_modules() -> list[Path]:
    return sorted(path for path in Path(harness.__file__).parent.glob("*.py")
                  if not path.name.startswith("test_") and path.name != "conftest.py")


def test_every_process_started_by_bench_is_the_sandbox_entry_point_or_classified() -> None:
    sites = {f"{path.stem}:{function}" for path in bench_modules() for function, _ in spawn_sites(path.read_text())}
    assert ENTRY_POINT in sites
    assert not sites - {ENTRY_POINT, *TRUSTED}, "route this through run_contained, or classify it in TRUSTED with its reason"
    assert not set(TRUSTED) - sites, "a TRUSTED entry no longer matches a process-starting site"


def names_a_pinned_binary(expression: ast.AST) -> bool:
    """True for ``pin.executable`` or a bare ``executable``; ``sys.executable`` is this interpreter."""
    return any((isinstance(node, ast.Attribute) and node.attr == "executable" and
                not (isinstance(node.value, ast.Name) and node.value.id == "sys")) or
               (isinstance(node, ast.Name) and node.id == "executable") for node in ast.walk(expression))


def test_host_metadata_reader_is_never_given_a_candidate_binary() -> None:
    for path in bench_modules():
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "inspect_producer" and node.args:
                assert not names_a_pinned_binary(node.args[0]), (path.name, node.lineno)


@pytest.mark.parametrize("text, expected", [("[pin.executable, 'help']", True), ("[executable]", True),
                                            ("[str(self.executable)]", True), ("[sys.executable, '-I']", False)])
def test_the_pinned_binary_check_sees_what_it_should(text: str, expected: bool) -> None:
    assert names_a_pinned_binary(ast.parse(text, mode="eval")) is expected


def test_only_the_sandbox_module_uses_the_launcher_constant() -> None:
    for path in bench_modules():
        assert path.name == "candidate_sandbox.py" or "SANDBOX_EXEC" not in path.read_text(), path.name


@pytest.mark.parametrize("call", [
    "subprocess.run(argv)", "subprocess.Popen(argv)", "subprocess.check_output(argv)", "Popen(argv)",
    "capture_command(argv)", "_metadata_command(argv)", "inspect_producer(argv)", "_run_product_check(argv)",
    "os.execv(argv[0], argv)", "os.system(text)", "os.posix_spawn(argv[0], argv, {})", "os.fork()",
])
def test_the_scan_sees_every_way_to_start_a_process(call: str) -> None:
    assert len(spawn_sites(f"def candidate_run(pin, argv, text):\n    return {call}\n")) == 1


def test_the_scan_ignores_calls_that_start_nothing() -> None:
    assert spawn_sites("def f(x):\n    return run(x) + x.run(x) + os.path.join(x)\n") == set()
